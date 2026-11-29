"""渠道上下文的判断逻辑：入口列表、CDN 节点、清单地址。

`core` 的三个缓存属性（launcher_info / cdn_node / game_index）与
`commands/checkout` 的跨服上下文原本各写了一遍同样的流程——
「逐个 api_urls 试 → 归一化 → 选 P 最大的可用节点 → 用节点拼清单地址」，
两边的错误文案不同，判断却必须一致。这里只留判断；网络请求由调用方注入，
错误文案也留在调用方（core 说「无法获取启动器配置信息」，
checkout 要说清是哪个服）。
"""

from queue import Queue
from threading import Thread
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from ww_manager.game.official import normalize_channel_index


def channel_urls(config: Dict[str, Any]) -> List[str]:
    """渠道的所有入口 URL：``api_urls`` 优先，其次单个 ``api_url``。"""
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
    """节点的 ``P``（优先级）；缺失或非数值按 0 处理，不让单个坏节点拖垮整组。"""
    try:
        return float(node.get("P") or 0)
    except (TypeError, ValueError):
        return 0.0


def pick_cdn_node(info: Dict[str, Any]) -> Optional[str]:
    """``K1``/``K2`` 都放通、``P`` 最大的节点地址；没有可用节点返回 None。"""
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
