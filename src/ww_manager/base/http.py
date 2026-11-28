# http.py
"""HTTP 访问层（控制面）。

统一 UA、超时与重试，把 urllib / requests 两套用法收敛到一处：

- 索引 JSON、版本号、补丁器下载这类「控制面」请求走本模块；
- 游戏资源的分块下载仍归 download.py——它需要 Range 请求、并发限流和逐块退避，
  外面再套一层通用重试会打乱取消与续传语义。

返回值约定：`request_json` / `content_length` 失败只返回 None（调用方按「没拿到」
处理），`request_bytes` / `stream_to_file` 失败抛 NetworkError（调用方按异常处理）。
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

from ww_manager.base.errors import NetworkError

logger = logging.getLogger("WW_Manager")


def _tool_version() -> str:
    """包里声明的版本号；取不到就退到 ``unknown``（UA 不该让模块 import 失败）。"""
    try:
        from importlib.metadata import PackageNotFoundError, version

        return version("ww-manager")
    except (PackageNotFoundError, ValueError):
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
    timeout: float = JSON_TIMEOUT,
    retries: int = RETRIES,
    log_errors: bool = True,
) -> Optional[Any]:
    """下载并解析 JSON；失败返回 None。"""

    def once() -> Any:
        # 索引文件动辄数 MB，显式要 gzip 省带宽；urllib 不像 requests 那样自动解压。
        req = _build_request(url, headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=timeout) as rsp:
            data = rsp.read()
            if "gzip" in rsp.headers.get("Content-Encoding", "").lower():
                data = gzip.decompress(data)
            return json.loads(data)

    try:
        return _with_retries(once, retries=retries)
    except Exception as e:
        if log_errors:
            logger.error(f"HTTP 请求失败 {url}: {e}")
        else:
            logger.debug(f"HTTP 请求失败 {url}: {e}")
        return None


def request_bytes(
    url: str,
    *,
    timeout: float = JSON_TIMEOUT,
    retries: int = RETRIES,
) -> bytes:
    """下载小文件到内存；失败抛 NetworkError。"""

    def once() -> bytes:
        with urllib.request.urlopen(_build_request(url), timeout=timeout) as rsp:
            return rsp.read()

    try:
        return _with_retries(once, retries=retries)
    except Exception as e:
        raise NetworkError(f"下载失败 {url}: {e}") from e


def stream_to_file(
    url: str,
    dest: Path,
    *,
    timeout: float = TOOL_TIMEOUT,
    chunk_size: int = 64 * 1024,
    hasher: Any = None,
) -> int:
    """流式下载到 dest（边下边算 hasher），返回写入字节数。

    大文件不重试：整段重下比让调用方保留「下载失败、下次再来」的语义更糟。
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    try:
        with urllib.request.urlopen(_build_request(url), timeout=timeout) as rsp, open(dest, "wb") as f:
            while True:
                chunk = rsp.read(chunk_size)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)
                if hasher is not None:
                    hasher.update(chunk)
    except Exception as e:
        raise NetworkError(f"下载失败 {url}: {e}") from e
    return written


def request_range(
    url: str,
    start: int,
    end: Optional[int] = None,
    *,
    timeout: float = TOOL_TIMEOUT,
    retries: int = RETRIES,
) -> bytes:
    """按字节区间下载（含 ``start``、含 ``end``）。

    只接受 206；CDN 忽略 Range 返回 200 时直接失败，避免把整个文件读进内存。
    """
    if start < 0 or (end is not None and end < start):
        raise ValueError(f"非法字节区间: {start}-{end}")

    def once() -> bytes:
        headers = {"Range": f"bytes={start}-{'' if end is None else end}"}
        req = _build_request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as rsp:
            if rsp.status != 206:
                raise NetworkError(f"服务器未按 Range 返回 206: {url} (status={rsp.status})")
            return rsp.read()

    try:
        return _with_retries(once, retries=retries)
    except NetworkError:
        raise
    except Exception as e:
        raise NetworkError(f"区间下载失败 {url} [{start}-{end}]: {e}") from e


def content_length(url: str, *, timeout: float = 10.0) -> Optional[int]:
    """HEAD 取 Content-Length；拿不到返回 None（不少 CDN 对 HEAD 直接 403）。"""
    try:
        req = _build_request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as rsp:
            cl = rsp.headers.get("Content-Length")
            if cl:
                return int(cl)
    except Exception as e:
        logger.debug(f"HEAD 请求获取文件大小失败 {url}: {e}")
    return None
