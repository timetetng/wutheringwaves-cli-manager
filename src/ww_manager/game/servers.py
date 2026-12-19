"""渠道上下文：入口列表、CDN 节点选择、清单地址拼接。

网络请求与错误文案由调用方提供。"""

from queue import Queue
from threading import Thread
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeGuard
from urllib.parse import urljoin

from ww_manager.game.official import normalize_channel_index


def channel_urls(config: Dict[str, Any]) -> List[str]:
    """渠道的所有入口 URL：api_urls 优先，其次单个 api_url。"""
    return [str(u) for u in (config.get("api_urls") or (config["api_url"],))]


def _race_first(
    urls: List[str], fetch: Callable[[str], Any], valid: Callable[[Any], bool]
) -> Optional[Tuple[str, Any]]:
    """并发请求小 JSON，返回第一个通过校验的响应；不等待慢备用。"""
    if not urls:
        return None
    queue: Queue[Tuple[str, Any]] = Queue()

    def worker(url: str) -> None:
        try:
            queue.put((url, fetch(url)))
        except Exception:
            queue.put((url, None))

    for url in urls:
        Thread(target=worker, args=(url,), daemon=True).start()
    for _ in urls:
        url, data = queue.get()
        if valid(data):
            return url, data
    return None


def _is_channel_info(data: Any) -> bool:
    return isinstance(data, dict) and bool(data.get("default") or data.get("resourcePacks"))


def fetch_channel_info(urls: List[str], fetch: Callable[[str], Any]) -> Optional[Dict[str, Any]]:
    """并发试入口，返回最先返回且有效的启动器 index（已归一化）。"""
    if len(urls) == 1:
        data = fetch(urls[0])
        return normalize_channel_index(data) if _is_channel_info(data) else None
    result = _race_first(urls, fetch, _is_channel_info)
    return normalize_channel_index(result[1]) if result else None


def _node_priority(node: Dict[str, Any]) -> float:
    """节点的 P（优先级）；缺失或非数值按 0 处理。"""
    try:
        return float(node.get("P") or 0)
    except (TypeError, ValueError):
        return 0.0


def pick_cdn_node(info: Dict[str, Any]) -> Optional[str]:
    """K1/K2 都放通、P 最大的节点地址；没有可用节点返回 None。"""
    nodes = (info.get("default") or {}).get("cdnList") or []
    valid = [
        n
        for n in nodes
        if isinstance(n, dict) and n.get("K1") == 1 and n.get("K2") == 1 and isinstance(n.get("url"), str) and n["url"]
    ]
    if not valid:
        return None
    return str(max(valid, key=_node_priority)["url"])


def index_file_uri(info: Dict[str, Any]) -> Optional[str]:
    """启动器配置里的清单文件相对路径。"""
    uri = ((info.get("default") or {}).get("config") or {}).get("indexFile")
    return uri if isinstance(uri, str) and uri else None


def index_url(info: Dict[str, Any], cdn: str) -> Optional[str]:
    """清单文件的完整 URL；配置里没写清单地址时返回 None。"""
    uri = index_file_uri(info)
    return urljoin(cdn, uri) if uri else None


def is_valid_bundle_config(data: Any) -> TypeGuard[Dict[str, Any]]:
    """官方画质配置是否同时包含资源包与 CDN 节点。"""
    return (
        isinstance(data, dict)
        and isinstance(data.get("resourcePacks"), dict)
        and bool(data["resourcePacks"])
        and isinstance(data.get("cdnList"), list)
        and bool(data["cdnList"])
    )


def index_sources(info: Dict[str, Any]) -> List[Tuple[str, str]]:
    """所有可用 CDN 的 (节点 URL, 清单 URL)，按原有 P 顺序去重。"""
    nodes = [n for n in ((info.get("default") or {}).get("cdnList") or []) if n.get("K1") == 1 and n.get("K2") == 1]
    nodes.sort(key=lambda n: n.get("P", 0), reverse=True)
    seen: set[str] = set()
    result: List[Tuple[str, str]] = []
    for node in nodes:
        cdn = str(node.get("url") or "").rstrip("/")
        url = index_url(info, cdn + "/") if cdn else None
        if not url or url in seen:
            continue
        seen.add(url)
        result.append((cdn + "/", url))
    return result


def fetch_index(info: Dict[str, Any], fetch: Callable[[str], Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    """并发探测各 CDN 的清单，返回 (实际响应节点, 清单)。"""
    sources = index_sources(info)
    if not sources:
        return None
    by_url = {url: cdn for cdn, url in sources}
    result = _race_first(
        [url for _cdn, url in sources],
        fetch,
        lambda data: isinstance(data, dict) and isinstance(data.get("resource"), list),
    )
    if not result:
        return None
    return by_url[result[0]], result[1]


def resources_base(info: Dict[str, Any]) -> str:
    """资源文件的前缀目录（去掉结尾斜杠）。"""
    default = info.get("default") or {}
    return (default.get("resourcesBasePath") or default.get("baseUrl") or "").rstrip("/")
