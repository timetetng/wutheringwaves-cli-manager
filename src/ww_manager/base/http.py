# http.py
"""控制面 HTTP 请求：UA、超时与重试。游戏资源的分块下载归 base.download。

失败约定：request_json / content_length 返回 None，request_bytes /
stream_to_file 抛 NetworkError。
"""

from __future__ import annotations

import gzip
import json
import logging
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar
from urllib.request import OpenerDirector, ProxyHandler, build_opener

from ww_manager.base import settings
from ww_manager.base.errors import NetworkError
from ww_manager.base.i18n import t

logger = logging.getLogger("WW_Manager")


def _tool_version() -> str:
    """包里声明的版本号；取不到就退到 unknown（UA 不该让模块 import 失败）。"""
    try:
        from importlib.metadata import version

        return version("ww-manager")
    except Exception:
        return "unknown"


# UA 只在这里拼一次：chunk_repair 与 download 都从这里导入。
# 写死版本的旧副本停在 2.0，而包早已是 2.x——发出去的 UA 一直谎报版本。
USER_AGENT = f"WW-Manager/{_tool_version()}"
JSON_TIMEOUT = 30.0
TOOL_TIMEOUT = 60.0
RETRIES = 3
BACKOFF = 0.5  # 第 1 次重试等 0.5s，第 2 次等 1s

_T = TypeVar("_T")
_RETRYABLE_HTTP = frozenset({429, 500, 502, 503, 504})
# 代理取自设置项 proxy；换值时重建 opener，其余时候复用。
_opener_cache: Optional[tuple[str, OpenerDirector]] = None


def _opener() -> OpenerDirector:
    """返回带代理配置的 opener；proxy 为空时沿用 http_proxy 等环境变量。"""
    global _opener_cache
    proxy = settings.get("proxy")
    if _opener_cache is not None and _opener_cache[0] == proxy:
        return _opener_cache[1]
    handler = ProxyHandler({"http": proxy, "https": proxy}) if proxy else ProxyHandler()
    opener = build_opener(handler)
    _opener_cache = (proxy, opener)
    return opener


def open_url(req: urllib.request.Request, *, timeout: float) -> Any:
    """打开请求并返回响应对象，调用方用 with 关闭。"""
    return _opener().open(req, timeout=timeout)


def _build_request(
    url: str,
    *,
    headers: Optional[dict] = None,
    method: Optional[str] = None,
) -> urllib.request.Request:
    merged = {"User-Agent": USER_AGENT}
    if headers:
        merged.update(headers)
    return urllib.request.Request(url, headers=merged, method=method)


def _retries(retries: Optional[int]) -> int:
    return settings.get("http.retries") if retries is None else retries


def _with_retries(fn: Callable[[], _T], *, retries: int, backoff: float = BACKOFF) -> _T:
    """按 4xx 不重试、5xx/网络错误重试的规则执行 fn。"""
    attempts = max(1, retries)
    last: Optional[BaseException] = None
    for attempt in range(attempts):
        try:
            return fn()
        except urllib.error.HTTPError as e:
            if e.code not in _RETRYABLE_HTTP:
                raise
            last = e
        except (urllib.error.URLError, HTTPException, OSError) as e:
            last = e
        if attempt + 1 < attempts:
            time.sleep(backoff * (2**attempt))
    assert last is not None
    raise last


def request_json(
    url: str,
    *,
    timeout: Optional[float] = None,
    retries: Optional[int] = None,
    log_errors: bool = True,
) -> Optional[Any]:
    """下载并解析 JSON；失败返回 None。省略 timeout 与 retries 时取 http.* 设置。"""
    wait: float = settings.get("http.timeout") if timeout is None else timeout

    def once() -> Any:
        # 索引文件动辄数 MB，显式要 gzip 省带宽；urllib 不像 requests 那样自动解压。
        req = _build_request(url, headers={"Accept-Encoding": "gzip"})
        with open_url(req, timeout=wait) as rsp:
            data = rsp.read()
            if "gzip" in rsp.headers.get("Content-Encoding", "").lower():
                data = gzip.decompress(data)
            return json.loads(data)

    try:
        return _with_retries(once, retries=_retries(retries))
    except Exception as e:
        if log_errors:
            logger.error(t("HTTP 请求失败 {url}: {e}", url=url, e=e))
        else:
            logger.debug(t("HTTP 请求失败 {url}: {e}", url=url, e=e))
        return None


def request_bytes(
    url: str,
    *,
    timeout: Optional[float] = None,
    retries: Optional[int] = None,
) -> bytes:
    """下载小文件到内存；失败抛 NetworkError。"""
    wait: float = settings.get("http.timeout") if timeout is None else timeout

    def once() -> bytes:
        with open_url(_build_request(url), timeout=wait) as rsp:
            return rsp.read()

    try:
        return _with_retries(once, retries=_retries(retries))
    except Exception as e:
        raise NetworkError(t("下载失败 {url}: {e}", url=url, e=e)) from e


def stream_to_file(
    url: str,
    dest: Path,
    *,
    timeout: Optional[float] = None,
    chunk_size: int = 64 * 1024,
    hasher: Any = None,
) -> int:
    """流式下载到 dest（边下边算 hasher），返回写入字节数。

    大文件不重试：整段重下比让调用方保留「下载失败、下次再来」的语义更糟。
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    wait: float = TOOL_TIMEOUT if timeout is None else timeout
    try:
        with open_url(_build_request(url), timeout=wait) as rsp, open(dest, "wb") as f:
            while True:
                chunk = rsp.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
                if hasher is not None:
                    hasher.update(chunk)
    except Exception as e:
        raise NetworkError(t("下载失败 {url}: {e}", url=url, e=e)) from e
    return written


def request_range(
    url: str,
    start: int,
    end: Optional[int] = None,
    *,
    timeout: Optional[float] = None,
    retries: Optional[int] = None,
) -> bytes:
    """按字节区间下载（含 start、含 end）。

    只接受 206；CDN 忽略 Range 返回 200 时直接失败，避免把整个文件读进内存。
    """
    if start < 0 or (end is not None and end < start):
        raise ValueError(t("非法字节区间: {start}-{end}", start=start, end=end))
    wait: float = TOOL_TIMEOUT if timeout is None else timeout

    def once() -> bytes:
        headers = {"Range": f"bytes={start}-{'' if end is None else end}"}
        req = _build_request(url, headers=headers)
        with open_url(req, timeout=wait) as rsp:
            if rsp.status != 206:
                raise NetworkError(t("服务器未按 Range 返回 206: {url} (status={rsp.status})", url=url, rsp=rsp))
            return rsp.read()

    try:
        return _with_retries(once, retries=_retries(retries))
    except NetworkError:
        raise
    except Exception as e:
        raise NetworkError(t("区间下载失败 {url} [{start}-{end}]: {e}", url=url, start=start, end=end, e=e)) from e


def content_length(url: str, *, timeout: float = 10.0) -> Optional[int]:
    """HEAD 取 Content-Length；拿不到返回 None（不少 CDN 对 HEAD 直接 403）。"""
    try:
        req = _build_request(url, method="HEAD")
        with open_url(req, timeout=timeout) as rsp:
            cl = rsp.headers.get("Content-Length")
            if cl:
                return int(cl)
    except Exception as e:
        logger.debug(t("HEAD 请求获取文件大小失败 {url}: {e}", url=url, e=e))
    return None
