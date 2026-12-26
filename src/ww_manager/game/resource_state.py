"""档位安装状态读取与版本解析。"""

import json
from pathlib import Path
from typing import Any, Dict, Optional, Protocol

from ww_manager.base.errors import ConfigError
from ww_manager.base.i18n import t
from ww_manager.base.paths import STATE, tier_marker_candidates
from ww_manager.game.local_state import detect_local_state
from ww_manager.game.tiers import DEFAULT_TIER, RESOURCE_TIERS


class ResourceStateView(Protocol):
    """只读版本解析需要的管理器能力。"""

    server_type: str
    game_folder: Path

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


def _detected_resource_state(deps: ResourceStateView) -> Dict[str, Any]:
    """没有 state.json 时从游戏原生文件还原可用的状态。"""
    game_folder = getattr(deps, "game_folder", None)
    if game_folder is None:
        return empty_resource_state()
    detected = detect_local_state(Path(game_folder))
    if detected.version is None and not detected.installed_tiers and detected.active_tier is None:
        return empty_resource_state()
    versions: Dict[str, str] = {}
    if detected.version:
        versions["common"] = detected.version
    versions.update(detected.installed_tiers)
    active = detected.active_tier or DEFAULT_TIER
    if active not in versions and detected.version:
        versions[active] = detected.version
    state = empty_resource_state()
    state["active_tier"] = active
    state["versions"] = versions
    if detected.server:
        state["common_server"] = detected.server
    return state


def read_resource_state(deps: ResourceStateView) -> Dict[str, Any]:
    """读取并校验档位安装记录；文件不存在时从游戏目录识别，损坏或不可读抛 ConfigError。"""
    path = deps._managed_path(STATE)
    if not path.exists():
        return _detected_resource_state(deps)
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
    markers = [deps._managed_path(relative) for relative in tier_marker_candidates(pack)]
    for marker in markers:
        try:
            data = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else {}
        except (OSError, ValueError):
            continue
        if (
            isinstance(data, dict)
            and isinstance(record, dict)
            and data.get("packName") == pack
            and data.get("version") == record.get("version")
        ):
            return record.get("version")
    return None
