"""从游戏目录原生文件只读识别版本、服务器与画质档位。"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from ww_manager.base.paths import (
    LAUNCHER_CONFIG,
    PACK_VERSION_DIR,
    SAVED_RESOURCES_DIR,
    SAVED_RESOURCES_VIDEO_DIR,
    SDK_CONFIG_PATHS,
    SDK_GLOBAL_DIR,
    SDK_MAINLAND_DIR,
    TIER_CONTENT_DIRS,
)
from ww_manager.base.versions import parse_version
from ww_manager.config import APPID_TO_SERVER, SERVER_CONFIGS
from ww_manager.game.tiers import RESOURCE_TIERS

_VERSION_DIR = re.compile(r"^\d+(?:\.\d+)+$")


@dataclass
class LocalGameState:
    """游戏目录原生文件能直接确认的状态。"""

    version: Optional[str] = None
    server: Optional[str] = None
    active_tier: Optional[str] = None
    installed_tiers: Dict[str, str] = field(default_factory=dict)


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _server_from_text(text: str) -> Optional[str]:
    lowered = text.lower()
    if "bilibili" in lowered:
        return "bilibili"
    if "global" in lowered or "oversea" in lowered:
        return "global"
    if "official" in lowered or "mainland" in lowered or "cn" in lowered:
        return "cn"
    return None


def _read_sdk(game_folder: Path) -> tuple[Optional[str], Optional[str]]:
    version: Optional[str] = None
    server: Optional[str] = None
    for fallback_server, relative in SDK_CONFIG_PATHS:
        data = _read_json(game_folder / relative)
        if not data:
            continue
        version = version or _text(data.get("KR_GameVersion"))
        channel = " ".join(
            filter(
                None,
                (
                    _text(data.get("KR_ChannelName")),
                    _text(data.get("KR_PackageName")),
                    _text(data.get("KR_ChannelId")),
                ),
            )
        )
        server = server or _server_from_text(channel) or fallback_server
    return version, server


def _read_launcher_config(game_folder: Path) -> Dict[str, Any]:
    return _read_json(game_folder / LAUNCHER_CONFIG)


def _server_from_config(config: Dict[str, Any]) -> Optional[str]:
    app_id = str(config.get("appId", "")).strip()
    return APPID_TO_SERVER.get(app_id)


def _version_dirs(game_folder: Path) -> list[str]:
    versions: list[str] = []
    resources = game_folder / SAVED_RESOURCES_DIR
    if resources.is_dir():
        for child in resources.iterdir():
            if child.is_dir() and child.name.lower() != "video" and _VERSION_DIR.match(child.name):
                versions.append(child.name)
    video = game_folder / SAVED_RESOURCES_VIDEO_DIR
    if video.is_dir():
        for tier_dir in video.iterdir():
            if not tier_dir.is_dir():
                continue
            for child in tier_dir.iterdir():
                if child.is_dir() and _VERSION_DIR.match(child.name):
                    versions.append(child.name)
    return versions


def _latest_version(versions: list[str]) -> Optional[str]:
    if not versions:
        return None
    return max(versions, key=parse_version)


def _content_present(game_folder: Path, tier: str) -> bool:
    directory = game_folder / TIER_CONTENT_DIRS[tier]
    if not directory.is_dir():
        return False
    try:
        return any(child.is_file() for child in directory.iterdir())
    except OSError:
        return False


def _marker_version(game_folder: Path, pack: str) -> Optional[str]:
    data = _read_json(game_folder / PACK_VERSION_DIR / f"{pack}.json")
    if _text(data.get("packName")) == pack:
        return _text(data.get("version"))
    return None


def _bundle_version(config: Dict[str, Any], tier: str) -> Optional[str]:
    bundles = config.get("bundles")
    if not isinstance(bundles, dict):
        return None
    record = bundles.get(tier.upper())
    if not isinstance(record, dict):
        return None
    return _text(record.get("version"))


def _detect_tiers(
    game_folder: Path, config: Dict[str, Any], version: Optional[str]
) -> tuple[Dict[str, str], Optional[str]]:
    installed: Dict[str, str] = {}
    for tier in RESOURCE_TIERS:
        present = _content_present(game_folder, tier)
        bundle_version = _bundle_version(config, tier)
        marker_version = _marker_version(game_folder, tier)
        if not present and not (bundle_version and marker_version):
            continue
        installed[tier] = bundle_version or marker_version or version or ""
    installed = {tier: value for tier, value in installed.items() if value}

    bundles = config.get("bundles")
    bundle_tiers = (
        [tier for tier in RESOURCE_TIERS if isinstance(bundles, dict) and tier.upper() in bundles]
        if isinstance(bundles, dict)
        else []
    )
    if len(bundle_tiers) == 1:
        active = bundle_tiers[0]
    elif "hd" in installed:
        active = "hd"
    elif "uhd" in installed:
        active = "uhd"
    elif "sd" in installed:
        active = "sd"
    elif bundle_tiers:
        active = bundle_tiers[0]
    else:
        active = "hd"
    return installed, active


def detect_local_state(game_folder: Path) -> LocalGameState:
    """读取游戏目录原生文件，不访问 .ww_manager，也不写任何文件。"""
    root = Path(game_folder)
    sdk_version, sdk_server = _read_sdk(root)
    config = _read_launcher_config(root)
    version = sdk_version or _text(config.get("version")) or _latest_version(_version_dirs(root))
    server = sdk_server or _server_from_config(config)
    if server is None:
        if (root / SDK_GLOBAL_DIR).is_dir():
            server = "global"
        elif (root / SDK_MAINLAND_DIR).is_dir():
            server = "cn"
    installed, active = _detect_tiers(root, config, version)
    return LocalGameState(version=version, server=server, active_tier=active, installed_tiers=installed)


def app_id_for_server(server: Optional[str]) -> Optional[str]:
    """服务器标识对应的官方 appId；未知服务器返回 None。"""
    if server not in SERVER_CONFIGS:
        return None
    return str(SERVER_CONFIGS[server]["appId"])
