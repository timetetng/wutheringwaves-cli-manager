"""渠道上下文的判断逻辑：入口列表、CDN 节点、清单地址。

`core` 的三个缓存属性（launcher_info / cdn_node / game_index）与
`commands/checkout` 的跨服上下文原本各写了一遍同样的流程——
「逐个 api_urls 试 → 归一化 → 选 P 最大的可用节点 → 用节点拼清单地址」，
两边的错误文案不同，判断却必须一致。这里只留判断；网络请求由调用方注入，
错误文案也留在调用方（core 说「无法获取启动器配置信息」，
checkout 要说清是哪个服）。
"""

from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urljoin

from ww_manager.game.official import normalize_channel_index


def channel_urls(config: Dict[str, Any]) -> List[str]:
    """渠道的所有入口 URL：``api_urls`` 优先，其次单个 ``api_url``。"""
    return [str(u) for u in (config.get("api_urls") or (config["api_url"],))]


def fetch_channel_info(urls: List[str], fetch: Callable[[str], Any]) -> Optional[Dict[str, Any]]:
    """按顺序试入口，返回第一个像启动器 index 的结果（已归一化）。"""
    for url in urls:
        data = fetch(url)
        if isinstance(data, dict) and (data.get("default") or data.get("resourcePacks")):
            return normalize_channel_index(data)
    return None


def pick_cdn_node(info: Dict[str, Any]) -> Optional[str]:
    """``K1``/``K2`` 都放通、``P`` 最大的节点地址；没有可用节点返回 None。"""
    nodes = (info.get("default") or {}).get("cdnList") or []
    valid = [n for n in nodes if n.get("K1") == 1 and n.get("K2") == 1]
    if not valid:
        return None
    return max(valid, key=lambda x: x["P"])["url"]


def index_file_uri(info: Dict[str, Any]) -> Optional[str]:
    """启动器配置里的清单文件相对路径。"""
    uri = ((info.get("default") or {}).get("config") or {}).get("indexFile")
    return uri if isinstance(uri, str) and uri else None


def index_url(info: Dict[str, Any], cdn: str) -> Optional[str]:
    """清单文件的完整 URL；配置里没写清单地址时返回 None。"""
    uri = index_file_uri(info)
    return urljoin(cdn, uri) if uri else None


def resources_base(info: Dict[str, Any]) -> str:
    """资源文件的前缀目录（去掉结尾斜杠）。"""
    default = info.get("default") or {}
    return (default.get("resourcesBasePath") or default.get("baseUrl") or "").rstrip("/")
