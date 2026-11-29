"""`ww status`：现状汇报。

只读：不发网络请求、不改任何文件。``latest`` 由调用方（CLI）传入，因为
「有没有新版本」是启动时后台线程查到的结果，不在这个用例的职责里。
"""

from pathlib import Path
from typing import Any, Dict, Optional

from rich.console import Console
from rich.table import Table

from ww_manager.base.versions import parse_version
from ww_manager.config import APPID_TO_SERVER
from ww_manager.game.tiers import TIER_NAMES, tier_state_label


def render_status(
    path: Path,
    *,
    launcher_data: Dict[str, Any],
    active_tier: Optional[str],
    tool_version: str,
    latest: Optional[str] = None,
    console: Optional[Console] = None,
) -> None:
    """把「装在哪、哪个服、什么版本、默认哪个档位」打成一张表。"""
    app_id = str(launcher_data.get("appId", ""))
    version_note = tool_version
    # 只有字符串才算「记得住的最新版本」：配置可能被手改成数字，那种值不该被当真。
    if isinstance(latest, str) and latest:
        try:
            if parse_version(latest) > parse_version(tool_version):
                version_note = f"{tool_version} → {latest}（可更新：ww update）"
        except (TypeError, ValueError):
            pass

    tier_note = f"{active_tier.upper()} · {TIER_NAMES[active_tier]}" if active_tier in TIER_NAMES else "未选择"

    table = Table.grid(padding=(0, 2))
    table.add_column(style="cyan", no_wrap=True)
    table.add_column(overflow="fold")
    table.add_row("目录", str(path))
    table.add_row("服务器", APPID_TO_SERVER.get(app_id, "未知"))
    table.add_row("游戏版本", str(launcher_data.get("version", "未知")))
    table.add_row("当前默认档位", tier_note)
    table.add_row("工具版本", version_note)
    (console or Console()).print(table, markup=False)


def render_tier_table(tiers, *, console: Optional[Console] = None) -> None:
    """非交互终端里的档位概览：只看本地安装记录，不联网、不校验。"""
    table = Table(box=None, padding=(0, 2))
    for heading in ("档位", "安装情况", "版本", "默认"):
        table.add_column(heading)
    for state in tiers:
        name = state["tier"]
        table.add_row(
            f"{name.upper()} · {TIER_NAMES.get(name, name)}",
            tier_state_label(state["state"]),
            state["version"] or "—",
            "●" if state["active"] else "",
        )
    out = console or Console()
    out.print(table, markup=False)
    out.print("本地安装记录；校验并修复：ww resource <tier>", style="dim", markup=False)
