"""档位安装状态读取与版本解析。"""

import json
from pathlib import Path
from typing import Any, Dict, Optional, Protocol

from ww_manager.base.errors import ConfigError
from ww_manager.base.i18n import t
from ww_manager.base.paths import STATE, tier_marker
from ww_manager.game.tiers import DEFAULT_TIER, RESOURCE_TIERS


class ResourceStateView(Protocol):
    """只读版本解析需要的管理器能力。"""

    server_type: str

    def _managed_path(self, relative: str) -> Path: ...
    def _read_local_config(self) -> Dict[str, Any]: ...


def empty_resource_state() -> Dict[str, Any]:
    """没有安装记录时的默认状态。"""
    return {"active_tier": DEFAULT_TIER, "versions": {}, "incomplete": []}


def parse_resource_state(data: Any) -> Dict[str, Any]:
    """校验 state.json 内容并补齐缺省字段；非法内容抛 ValueError。"""
    if not isinstance(data, dict) or data.get("active_tier") not in (*RESOURCE_TIERS, None):
        raise ValueError(t("当前档位非法"))
    if not isinstance(data.get("versions"), dict) or not isinstance(data.get("incomplete", []), list):
        raise ValueError(t("分包版本记录非法"))
    data.setdefault("active_tier", None)
    data.setdefault("incomplete", [])
    if any(not isinstance(v, str) or not v for v in data["versions"].values()):
        raise ValueError(t("分包版本必须为非空字符串"))
    return data


def read_resource_state(deps: ResourceStateView) -> Dict[str, Any]:
    """读取并校验档位安装记录；文件不存在返回默认状态，损坏或不可读抛 ConfigError。"""
    path = deps._managed_path(STATE)
    if not path.exists():
        return empty_resource_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return parse_resource_state(data)
    except (OSError, ValueError) as e:
        raise ConfigError(t("无法读取档位选择记录: {e}", e=e)) from e


def current_resource_tier(deps: ResourceStateView) -> str:
    tier = read_resource_state(deps)["active_tier"]
    if tier is None:
        raise ConfigError(t("当前档位已被移除，请先运行 ww resource <tier> 选择档位"))
    return tier


def resource_pack_version(deps: ResourceStateView, pack: str) -> Optional[str]:
    state = read_resource_state(deps)
    versions = state["versions"]
    if pack in versions and (pack != "common" or state.get("common_server") == deps.server_type):
        return versions[pack]
    cfg = deps._read_local_config()
    if pack == "common" or (pack == "hd" and state["active_tier"] == "hd"):
        # 旧安装默认 HD；显式选择其它档位后不能假定 HD 也已安装。
        return cfg.get("version")
    record = cfg.get("bundles", {}).get(pack.upper(), {})
    marker = deps._managed_path(tier_marker(pack))
    try:
        data = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else {}
        if (
            isinstance(data, dict)
            and isinstance(record, dict)
            and data.get("packName") == pack
            and data.get("version") == record.get("version")
        ):
            return record.get("version")
    except (OSError, ValueError):
        pass
    return None
