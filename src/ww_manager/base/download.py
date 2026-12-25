# download.py
"""下载：单文件分段并发、批量并行、断点续传与进度。"""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
import weakref
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Callable, List, Optional
from urllib.request import Request

if TYPE_CHECKING:  # 进度条由 ui/ 渲染，这里只借用类型名
    from rich.progress import Progress, TaskID

from ww_manager.base import settings, verify
from ww_manager.base.errors import DownloadSpaceError, DownloadStalled, NetworkError
from ww_manager.base.http import USER_AGENT, open_url
from ww_manager.base.i18n import t

logger = logging.getLogger("WW_Manager")


# 分段与停滞参数见 settings.OPTIONS 的 download.* 项。
SEGMENT_BLOCK_SIZE = 16 * 1024 * 1024
MIN_SEGMENT_BLOCK_SIZE = 2 * 1024 * 1024
READ_SIZE = 256 * 1024
# 对端不断连接、只把数据拖成细流时，socket 超时（单次 recv 上限）不会触发，整块会一直
# 等下去并占住连接预算。这里按窗口统计速率：低于 max(下限, 峰值 2%) 即判停滞并重开连接。

TEMP_SUFFIX = ".temp"
SEGMENT_SUFFIX = ".segments"
# 中间文件修改时间在这个秒数内的不清理：可能是别的进程正在写的下载。
STALE_TEMP_AGE = 3600.0

_sessions_lock = threading.Lock()
_sessions: "weakref.WeakSet[DownloadSession]" = weakref.WeakSet()


class DownloadSession:
    """一次下载过程的共享状态：取消标志、连接预算、分段参数。

    模块级 default_session 供 CLI 使用；调用方可自建 session 传入，
    这样两批下载并行时不会互相打断、也不会共享连接预算。
    """

    def __init__(
        self,
        *,
        segments: Optional[int] = None,
        max_connections: Optional[int] = None,
        segment_threshold: Optional[int] = None,
        block_size: Optional[int] = None,
        read_size: Optional[int] = None,
        stall_seconds: Optional[float] = None,
        stall_rate: Optional[int] = None,
        global_stall_seconds: Optional[float] = None,
    ) -> None:
        # None 表示跟随用户设置，取值在每次访问时解析，改配置不必重建 session。
        self._segments = segments
        self._max_connections = max_connections
        self._segment_threshold = segment_threshold
        self._block_size = block_size
        self._read_size = read_size
        self._stall_seconds = stall_seconds
        self._stall_rate = stall_rate
        self._global_stall_seconds = global_stall_seconds
        self._slots: Optional[threading.BoundedSemaphore] = None
        self._cancel = threading.Event()
        self._active_lock = threading.Lock()
        self._active = 0
        self._segmented = 0
        self._bytes = 0
        self._epoch = 0
        with _sessions_lock:
            _sessions.add(self)

    @property
    def segments(self) -> int:
        return settings.get("download.segments") if self._segments is None else self._segments

    @property
    def max_connections(self) -> int:
        return settings.get("download.connections") if self._max_connections is None else self._max_connections

    @property
    def segment_threshold(self) -> int:
        if self._segment_threshold is None:
            return int(settings.get("download.segment_threshold"))
        return self._segment_threshold

    def block_size_for(self, expected_size: int) -> int:
        """该文件的分段块大小；显式指定时直接使用，否则按文件大小与分段数自适应。"""
        if self._block_size is not None:
            return self._block_size
        return _segment_block_size(expected_size, self.segments)

    @property
    def read_size(self) -> int:
        return READ_SIZE if self._read_size is None else self._read_size

    @property
    def stall_seconds(self) -> float:
        return settings.get("download.stall_seconds") if self._stall_seconds is None else self._stall_seconds

    @property
    def stall_rate(self) -> int:
        return settings.get("download.stall_rate") if self._stall_rate is None else self._stall_rate

    @property
    def global_stall_seconds(self) -> float:
        if self._global_stall_seconds is None:
            return float(settings.get("download.global_stall_seconds"))
        return self._global_stall_seconds

    def note_bytes(self, count: int) -> None:
        """累计本 session 收到的字节，供全局停滞看门狗判断整批有没有进展。"""
        if count <= 0:
            return
        with self._active_lock:
            self._bytes += count

    def total_bytes(self) -> int:
        with self._active_lock:
            return self._bytes

    def reconnect_epoch(self) -> int:
        return self._epoch

    def force_reconnect(self) -> None:
        """作废所有在途块，让它们重开连接（全局看门狗在整批无进展时调用）。"""
        with self._active_lock:
            self._epoch += 1

    @property
    def slots(self) -> threading.BoundedSemaphore:
        """连接预算：按「块」申请，避免批量下载时 文件数 × 分段数 把连接数撑爆。"""
        if self._slots is None:
            self._slots = threading.BoundedSemaphore(max(1, self.max_connections))
        return self._slots

    def reset_connection_budget(self) -> None:
        """丢弃当前预算池，下次取用时按最新的 max_connections 重建。"""
        self._slots = None

    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        """请求中止本 session 的所有下载；已下载的块会写入续传状态。"""
        self._cancel.set()

    def enter(self) -> None:
        """登记一次下载；同一批下载的第一个负责清除上一批遗留的中断标志。"""
        with self._active_lock:
            if self._active == 0:
                self._cancel.clear()
            self._active += 1

    def exit(self) -> None:
        with self._active_lock:
            self._active -= 1

    def enter_segmented(self) -> None:
        """登记一个正在进行的文件分段下载。"""
        with self._active_lock:
            self._segmented += 1

    def exit_segmented(self) -> None:
        with self._active_lock:
            self._segmented -= 1

    def active_segmented(self) -> int:
        """返回当前同时进行的分段下载文件数。"""
        with self._active_lock:
            return self._segmented


class _DownloadCancelled(Exception):
    """内部信号：当前下载被用户中止。"""


default_session = DownloadSession()


def download_cancelled() -> bool:
    """供分块修复等外部循环复用的取消标志。"""
    return default_session.cancelled()


def cancel_downloads() -> None:
    """请求中止所有进行中的下载（作用于默认 session）。"""
    default_session.cancel()


def cancel_all_download_sessions() -> None:
    """请求中止当前进程内所有活跃下载 session（供协议服务取消活动任务）。"""
    with _sessions_lock:
        sessions = list(_sessions)
    for session in sessions:
        session.cancel()


def available_disk_space(target: Path) -> Optional[int]:
    try:
        while not target.exists() and target != target.parent:
            target = target.parent
        return shutil.disk_usage(target).free
    except OSError as e:
        logger.warning(t("无法读取目标磁盘可用空间，无法保证空间充足: {e}", e=e))
        return None


def format_bytes(size: int) -> str:
    return t("{gib} GiB ({size} 字节)", gib=f"{size / 1024**3:.2f}", size=f"{size:,}")


def space_shortage(required: int, free: Optional[int]) -> Optional[str]:
    if free is None or required <= free:
        return None
    return t(
        "空间不足：需下载 {required}，可用 {free}，差额 {gap}；可使用 --force 仅绕过空间检查",
        required=format_bytes(required),
        free=format_bytes(free),
        gap=format_bytes(required - free),
    )


def check_space_requirement(tasks: List[dict], free: Optional[int], force_space: bool = False) -> None:
    """按待下载文件清单求和，不扣续传、不计解压与预留；未知大小只警告。"""
    if any(task.get("size") is None for task in tasks):
        logger.warning(t("部分下载文件大小未知，仅检查已知大小，无法保证空间充足"))
    required = sum(int(task.get("size") or 0) for task in tasks)
    shortage = space_shortage(required, free)
    if shortage:
        if not force_space:
            raise DownloadSpaceError(shortage)
        logger.warning(t("{shortage}；已通过 --force 强制继续，文件校验仍然有效", shortage=shortage))


# --- 分段下载 ---


def probe_range_support(url: str, timeout: float = 15) -> Optional[int]:
    """探测 CDN 是否返回 206 与总大小；不支持分段时返回 None。"""
    request = Request(url, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"})
    try:
        with open_url(request, timeout=timeout) as response:
            if response.status != 206:
                return None
            match = re.match(r"bytes 0-0/(\d+)", response.headers.get("Content-Range", "") or "")
            if match:
                return int(match.group(1))
    except Exception as e:
        logger.debug(t("分段探测失败 {url}: {e}", url=url, e=e))
    return None


def _segment_state_path(temp_file: Path) -> Path:
    return temp_file.with_name(temp_file.name + ".segments")


def _segment_header(size: int, block: int) -> str:
    return f"size {size}\nblock {block}\n"


def _load_segment_done(state_path: Path, size: int, block: int) -> Optional[set]:
    """读取已完成块；头部不匹配视为无有效状态。"""
    try:
        lines = state_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) < 2:
        return None
    if lines[0].strip() != f"size {size}" or lines[1].strip() != f"block {block}":
        return None
    done = set()
    for line in lines[2:]:
        try:
            done.add(int(line))
        except ValueError:
            continue
    return done


def clear_segment_state(temp_file: Path) -> None:
    _segment_state_path(temp_file).unlink(missing_ok=True)


def sweep_stale_temp(root: Path, min_age: float = STALE_TEMP_AGE) -> int:
    """删除正式文件已存在的下载中间文件，返回删除数量。

    下载成功时中间文件会被替换成正式文件，进程被中断时则留在原地。正式文件
    存在说明这份中间文件不会再被续传使用。修改时间在 min_age 秒以内的跳过，
    以免删掉并行进程正在写的下载；正式文件缺失的中间文件是可续传的进度，保留。

    扫描范围是 root 下的全部子目录，跳过软链接与工具托管目录。
    """
    removed = 0
    base = Path(root)
    if not base.is_dir():
        return 0
    now = time.time()
    for current, directories, files in os.walk(base, followlinks=False):
        directories[:] = [d for d in directories if not (Path(current) / d).is_symlink()]
        for name in files:
            path = Path(current) / name
            if path.is_symlink():
                continue
            if name.endswith(SEGMENT_SUFFIX):
                # 状态文件跟着中间文件走：中间文件没了，它就是孤儿。
                if not path.with_name(name[: -len(SEGMENT_SUFFIX)]).exists():
                    with suppress(OSError):
                        path.unlink()
                        removed += 1
                continue
            if not name.endswith(TEMP_SUFFIX):
                continue
            final = path.with_name(name[: -len(TEMP_SUFFIX)])
            if not final.is_file():
                continue
            try:
                if now - path.stat().st_mtime < min_age:
                    continue
            except OSError:
                continue
            for victim in (path, _segment_state_path(path)):
                with suppress(OSError):
                    victim.unlink()
                    removed += 1
    if removed:
        logger.info(t("清理下载中间文件: {count} 个", count=removed))
    return removed


def _segment_done_bytes(temp_file: Path, expected_size: int, block: int) -> int:
    """已完成块折合的字节数。

    续传时先用它给进度条打底：否则这些字节会在校验通过那一刻一次性加进总进度，
    速度显示被冲成几 GB/s。
    """
    if expected_size <= 0 or block <= 0 or not temp_file.is_file():
        return 0
    done = _load_segment_done(_segment_state_path(temp_file), expected_size, block)
    if not done:
        return 0
    total = 0
    for index in done:
        start = index * block
        if 0 <= start < expected_size:
            total += min(block, expected_size - start)
    return total


def _prepare_segment_state(temp_file: Path, expected_size: int, block: int) -> set:
    """准备临时文件与状态；粗粒度续传：只记录已完成块号。"""
    state_path = _segment_state_path(temp_file)
    done = _load_segment_done(state_path, expected_size, block) if temp_file.is_file() else None
    if done is None:
        temp_file.unlink(missing_ok=True)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(_segment_header(expected_size, block), encoding="utf-8")
        with temp_file.open("wb") as stream:
            stream.truncate(expected_size)
        return set()
    with temp_file.open("r+b") as stream:
        if os.fstat(stream.fileno()).st_size != expected_size:
            stream.truncate(expected_size)
    return done


class _StallGuard:
    """按窗口统计读取速率，低于阈值即判定对端停滞。

    服务器不断连接、只把数据拖成细流时，单次 recv 不会超时，整块会永远等下去。
    同时把已读字节记到 session，供全局看门狗判断整批是否有进展。
    """

    def __init__(
        self,
        window: float,
        min_rate: float,
        clock: Callable[[], float] = time.monotonic,
        ratio: float = 0.1,
        session: Optional[DownloadSession] = None,
    ) -> None:
        self.window = max(1.0, window)
        self.min_rate = max(0.0, float(min_rate))
        self.clock = clock
        self.ratio = ratio
        self.session = session
        self._epoch = session.reconnect_epoch() if session is not None else 0
        self._window_started = clock()
        self._window_bytes = 0
        self._peak = 0.0

    def add(self, count: int) -> Optional[str]:
        """累计一次读取；窗口到点且速率过低时返回停滞说明，否则返回 None。

        阀值是「峰值 * ratio 与绝对下限的高者」：先快后掉能立刻认出，一直很慢的链路
        因为峰值也低而不会误判。
        """
        if self.session is not None:
            self.session.note_bytes(count)
            if self.session.reconnect_epoch() != self._epoch:
                return t("整批长时间无进展，按看门狗重建连接")
        self._window_bytes += count
        elapsed = self.clock() - self._window_started
        if elapsed < self.window:
            return None
        rate = self._window_bytes / elapsed
        window_bytes = self._window_bytes
        self._window_bytes = 0
        self._window_started = self.clock()
        if rate >= max(self.min_rate, self._peak * self.ratio):
            self._peak = max(self._peak, rate)
            return None
        return t(
            "{seconds} 秒内只收到 {kib} KiB（{rate} KiB/s）",
            seconds=f"{elapsed:.0f}",
            kib=f"{window_bytes / 1024:.0f}",
            rate=f"{rate / 1024:.1f}",
        )


def _download_block(
    url: str,
    temp_file: Path,
    start: int,
    end: int,
    on_bytes,
    timeout: float = 30,
    cancel: Callable[[], bool] = download_cancelled,
    read_size: int = READ_SIZE,
    guard: Optional[_StallGuard] = None,
) -> None:
    """下载 [start, end] 一个块，写入临时文件对应偏移；每线程使用独立句柄。"""
    headers = {"User-Agent": USER_AGENT, "Range": f"bytes={start}-{end}"}
    request = Request(url, headers=headers)
    # 读超时短于停滞窗口，卡住的 recv 才能及时回到循环里做速率判定。
    read_timeout = timeout if guard is None else max(3.0, min(timeout, guard.window / 2))
    with open_url(request, timeout=read_timeout) as response:
        if response.status != 206:
            raise NetworkError(t("分段请求未返回 206: HTTP {status}", status=response.status))
        content_range = response.headers.get("Content-Range", "")
        if not content_range.startswith(f"bytes {start}-"):
            raise NetworkError(t("无效的分段 Content-Range: {range}", range=content_range))
        remaining = end - start + 1
        with temp_file.open("r+b") as stream:
            stream.seek(start)
            while remaining > 0:
                if cancel():
                    raise _DownloadCancelled(t("下载已中断"))
                try:
                    chunk = response.read(min(read_size, remaining))
                except TimeoutError as exc:
                    raise DownloadStalled(t("连续 {seconds} 秒没有收到数据", seconds=f"{read_timeout:.0f}")) from exc
                if not chunk:
                    raise NetworkError(t("分段连接提前结束"))
                stream.write(chunk)
                remaining -= len(chunk)
                on_bytes(len(chunk))
                if guard is not None:
                    stalled = guard.add(len(chunk))
                    if stalled:
                        raise DownloadStalled(stalled)


def _segment_block_size(expected_size: int, segments: int) -> int:
    """按文件大小与分段数计算块大小，结果限制在上下限之间。"""
    target = (expected_size + max(1, segments) - 1) // max(1, segments)
    floor = min(SEGMENT_BLOCK_SIZE, MIN_SEGMENT_BLOCK_SIZE)
    return max(floor, min(SEGMENT_BLOCK_SIZE, target))


def _segment_thread_count(session: DownloadSession, pending: int) -> int:
    """按活跃分段文件数平分连接预算，计算单文件的工作线程数。"""
    per_file = max(1, session.max_connections // max(1, session.active_segmented()))
    return max(1, min(session.segments, per_file, pending))


def _download_segmented(
    url: str,
    temp_file: Path,
    expected_size: int,
    report,
    block: Optional[int] = None,
    timeout: float = 30,
    session: Optional[DownloadSession] = None,
    on_stall: Optional[Callable[[str], None]] = None,
) -> bool:
    """多连接分段下载同一临时文件；失败时保留状态供下次续传。

    单个块判定停滞时会关掉这连接重试，最多 3 次；``on_stall`` 用来把停滞原因
    报给调用方（通常上限一次，避免一批文件刷屏）。
    """
    session = session or default_session
    if expected_size <= 0:
        return False
    if block is None:
        block = session.block_size_for(expected_size)
    total_blocks = (expected_size + block - 1) // block
    done = _prepare_segment_state(temp_file, expected_size, block)
    pending = [index for index in range(total_blocks) if index not in done]
    if not pending:
        return True

    state_path = _segment_state_path(temp_file)
    queue = deque(pending)
    lock = threading.Lock()
    errors: List[Exception] = []
    semaphore = session.slots
    state_stream = state_path.open("a", encoding="utf-8")
    closed = False
    session.enter_segmented()
    try:
        threads_count = _segment_thread_count(session, len(pending))

        def worker() -> None:
            while True:
                with lock:
                    if closed or not queue or session.cancelled():
                        return
                    index = queue.popleft()
                start = index * block
                end = min(start + block, expected_size) - 1
                for attempt in range(3):
                    sent = [0]

                    def on_bytes(count: int, sent=sent) -> None:
                        sent[0] += count
                        report(count)

                    # 带超时地拿预算：预算全被停滞的连接占住时，其余 worker 也能响应取消。
                    while not semaphore.acquire(timeout=0.5):
                        if closed or session.cancelled():
                            return
                    guard = _StallGuard(session.stall_seconds, session.stall_rate, session=session)
                    failure = None
                    cancelled = False
                    try:
                        _download_block(
                            url,
                            temp_file,
                            start,
                            end,
                            on_bytes,
                            timeout=timeout,
                            cancel=session.cancelled,
                            read_size=session.read_size,
                            guard=guard,
                        )
                    except _DownloadCancelled:
                        cancelled = True
                    except Exception as exc:
                        failure = exc
                    finally:
                        # 退避期间不能攥着连接预算，否则失败块会拖死其他文件。
                        semaphore.release()
                    if cancelled:
                        report(-sent[0])
                        return
                    if failure is None:
                        break
                    report(-sent[0])
                    if isinstance(failure, DownloadStalled) and on_stall is not None:
                        on_stall(str(failure))
                    if attempt == 2:
                        with lock:
                            if len(errors) < 5:
                                errors.append(failure)
                        return
                    time.sleep(1 + attempt)
                with lock:
                    # 中断后主线程会关流；此时不能再写，否则 daemon 线程里抛
                    # ValueError: I/O operation on closed file。漏记一个块只会多下一次分块。
                    if closed:
                        return
                    state_stream.write(f"{index}\n")
                    state_stream.flush()

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(threads_count)]
        for thread in threads:
            thread.start()
        try:
            while True:
                alive = [t for t in threads if t.is_alive()]
                if not alive:
                    break
                # join 加超时才能接住 Ctrl-C：无超时的 join 在 CPython 里不会中断。
                for thread in alive:
                    thread.join(0.2)
        except KeyboardInterrupt:
            session.cancel()
            deadline = time.monotonic() + 5
            for thread in threads:
                thread.join(max(0.0, deadline - time.monotonic()))
            raise
    finally:
        with lock:
            closed = True
            state_stream.close()
        session.exit_segmented()

    if session.cancelled():
        raise KeyboardInterrupt

    if errors:
        logger.debug(t("分段下载未完成 {name}: {error}", name=temp_file.name, error=errors[0]))
        return False
    return True


def download_single_file(
    url: str,
    dest: Path,
    expected_size: int,
    progress: Optional[Progress] = None,
    overall_task_id: Optional[TaskID] = None,
    resume_support: bool = True,
    expected_md5: Optional[str] = None,
    chunk_infos: Optional[List[dict]] = None,
    on_verified: Optional[Callable[[Path, str], None]] = None,
    session: Optional[DownloadSession] = None,
    log_error: Optional[Callable[[str], None]] = None,
) -> bool:
    """
    下载单个文件，支持断点续传和进度显示

    大文件（>= SEGMENT_THRESHOLD）在 CDN 支持 Range 时自动分段多连接下载；
    分段状态记录在 <temp>.segments，粗粒度续传（只补未完成的块）。

    Args:
        url: 下载URL
        dest: 目标路径
        expected_size: 期望文件大小
        progress: Rich Progress实例
        overall_task_id: 总任务ID（用于更新总进度）
        resume_support: 是否支持断点续传
        expected_md5: 可选的清单 MD5，临时文件通过校验后才替换目标
        chunk_infos: 可选的 chunkInfos；目标文件已存在但不合格时只重取坏块
        on_verified: 落盘后回调 (dest, md5)，把刚算过的摘要交给调用方，避免再读一遍
        session: 下载会话，提供取消标志、连接预算与分段参数；默认使用全局 session
        log_error: 失败日志回调；默认直接记录 error 级日志

    Returns:
        是否成功
    """
    session = session or default_session
    emit_error = log_error or logger.error
    dest.parent.mkdir(parents=True, exist_ok=True)
    session.enter()

    task_id: Optional[TaskID] = None
    task_completed = 0

    temp_file = dest.with_suffix(dest.suffix + ".temp")
    # 总进度条按每个文件当前的字节数累加：reported 是本文件已经计入总条的量，
    # 可以是负数增量的基准。重试会先把该文件已计入的量退回去，否则同一份文件
    # 每重试一次就再累加一遍，总条会提前到 100% 并卡在「?」速度。
    # 分成两个量是因为这里有两种上报方式：绝对量（update_progress，复位时会把
    # completed 调小）与增量（report_bytes，分段下载）。
    reported = 0
    progress_lock = threading.Lock()

    def _ensure_task(completed: int) -> None:
        """进度行延迟到收到第一批数据时再创建，避免等待连接期间显示空速度。"""
        nonlocal task_id
        if progress is None or task_id is not None:
            return
        # 配色由传入的 Progress 决定（ui.progress 会按任务号上色），引擎只提供文件名。
        task_id = progress.add_task(
            description=dest.name,
            total=expected_size if expected_size > 0 else None,
            completed=completed,
        )

    def _advance_overall(delta: int) -> None:
        nonlocal reported
        if progress is None or overall_task_id is None or delta == 0:
            return
        progress.update(overall_task_id, advance=delta)
        reported += delta

    def update_progress(completed: int, *, received: bool = False) -> None:
        """更新本文件与总进度；received 为真表示该量来自本次收到的数据。"""
        nonlocal task_completed
        if not progress:
            return
        with progress_lock:
            if expected_size > 0:
                completed = max(0, min(completed, expected_size))
            delta = completed - task_completed
            previous = task_completed
            task_completed = completed
            if received and delta > 0:
                _ensure_task(previous)
            if task_id is not None:
                progress.update(task_id, completed=completed)
            _advance_overall(completed - reported)

    def report_bytes(delta: int) -> None:
        """分段下载的增量上报：本任务的条按 delta 走，总条按「还剩多少」封顶。

        不封顶的话，一次「下载完整 → MD5 不符 → 丢弃重下」会让总条多走一整份文件。
        expected_size <= 0 表示大小未知，此时无从封顶，按原样累加。
        """
        nonlocal task_completed
        if not progress:
            return
        with progress_lock:
            if delta > 0:
                _ensure_task(task_completed)
            if task_id is not None:
                progress.update(task_id, advance=delta)
            task_completed += delta
            if expected_size > 0:
                delta = min(delta, expected_size - reported)
            _advance_overall(delta)

    verified_digest: List[Optional[str]] = [None]
    stall_reasons: List[str] = []

    def note_stall(reason: str) -> None:
        """停滞只报第一次：同一文件多块同时停滞时不该刷屏。"""
        if not stall_reasons:
            logger.warning(t("{name} 下载停滞：{reason}；正在重建连接重试", name=dest.name, reason=reason))
        stall_reasons.append(reason)

    def verified() -> bool:
        if not temp_file.is_file():
            return False
        try:
            size = temp_file.stat().st_size
        except OSError:
            return False
        if expected_size > 0 and size != expected_size:
            return False
        if expected_md5 is None:
            if expected_size > 0:
                return True
            # 大小与摘要都不知道时无法判断完整性，不能拿存在当成功。
            emit_error(t("{name} 下载大小与摘要均未知，拒绝使用无法校验的文件", name=dest.name))
            return False
        digest = verify.safe_file_md5(temp_file)
        if digest is None:
            return False
        verified_digest[0] = digest
        return digest == expected_md5.lower()

    def accept() -> bool:
        """校验通过后落盘，并把已算出的摘要回报给调用方（名单没给 md5 时不回报）。"""
        # 先替换再清状态：替换失败时临时文件与分段状态都还在，续传能接着用；
        # 反过来先清状态，文件没换成，下次就只剩一个来历不明的 .temp。
        temp_file.replace(dest)
        clear_segment_state(temp_file)
        update_progress(expected_size)
        digest = verified_digest[0]
        if on_verified is not None and digest and expected_md5 is not None and digest == expected_md5.lower():
            on_verified(dest, digest)
        return True

    try:
        # 目标已存在且已损坏时，按官方分块 md5 只重取坏块：丢一个 100 MiB 块不该重下整个补丁。
        if chunk_infos and expected_size > 0 and dest.is_file() and not dest.is_symlink():
            from .chunk_repair import repair_file

            try:
                repaired = repair_file(
                    url,
                    dest,
                    chunk_infos,
                    expected_md5,
                    cancelled=session.cancelled,
                    on_verified=on_verified,
                    on_bytes=report_bytes,
                )
            except BaseException:
                update_progress(0)
                raise
            if repaired:
                update_progress(expected_size)
                return True
            update_progress(0)

        for attempt in range(3):
            try:
                if dest.is_symlink() or temp_file.is_symlink():
                    raise NetworkError(t("拒绝通过软链接写入下载文件"))
                if expected_size < 0:
                    raise NetworkError(t("文件大小不能为负数"))
                if expected_size > 0 and temp_file.exists() and temp_file.stat().st_size >= expected_size:
                    if verified():
                        return accept()
                    # 分段状态还在时保留文件和状态，交给分段下载按块续传。
                    if not _segment_state_path(temp_file).exists():
                        temp_file.unlink()
                        clear_segment_state(temp_file)

                if resume_support and expected_size >= session.segment_threshold:
                    remote_size = probe_range_support(url)
                    if remote_size == expected_size:
                        update_progress(
                            _segment_done_bytes(temp_file, expected_size, session.block_size_for(expected_size))
                        )
                        if not _download_segmented(
                            url, temp_file, expected_size, report_bytes, session=session, on_stall=note_stall
                        ):
                            logger.debug(t("分段下载未完成，保留临时文件以便续传: {name}", name=dest.name))
                            reason = t("（最近一次停滞：{reason}）", reason=stall_reasons[-1]) if stall_reasons else ""
                            raise NetworkError(t("分段下载未完成: {name}{reason}", name=dest.name, reason=reason))
                        if verified():
                            return accept()
                        clear_segment_state(temp_file)
                        temp_file.unlink(missing_ok=True)
                        update_progress(0)
                        raise NetworkError(t("文件大小或 MD5 校验失败: {name}", name=dest.name))

                resume_byte = temp_file.stat().st_size if resume_support and temp_file.exists() else 0
                headers = {"User-Agent": USER_AGENT}
                if resume_byte:
                    headers["Range"] = f"bytes={resume_byte}-"
                update_progress(resume_byte)

                req = Request(url, headers=headers)
                with open_url(req, timeout=max(3.0, min(15.0, session.stall_seconds / 2))) as rsp:
                    if rsp.status not in (200, 206):
                        raise NetworkError(f"HTTP {rsp.status}")
                    if rsp.status == 206:
                        content_range = rsp.headers.get("Content-Range", "")
                        if not content_range.startswith(f"bytes {resume_byte}-"):
                            temp_file.unlink(missing_ok=True)
                            raise NetworkError(t("无效的 Content-Range: {range}", range=content_range))
                    else:
                        # CDN 忽略 Range 时从头覆盖，不能把完整响应追加到断点之后。
                        resume_byte = 0
                    update_progress(resume_byte)
                    mode = "ab" if resume_byte else "wb"
                    guard = _StallGuard(session.stall_seconds, session.stall_rate, session=session)
                    with temp_file.open(mode) as stream:
                        while True:
                            if session.cancelled():
                                raise KeyboardInterrupt
                            chunk = rsp.read(session.read_size)
                            if not chunk:
                                break
                            stream.write(chunk)
                            resume_byte += len(chunk)
                            if expected_size > 0:
                                update_progress(min(resume_byte, expected_size), received=True)
                            else:
                                update_progress(resume_byte, received=True)
                            stalled = guard.add(len(chunk))
                            if stalled:
                                raise DownloadStalled(stalled)

                if verified():
                    return accept()
                if expected_size > 0 and temp_file.stat().st_size >= expected_size:
                    temp_file.unlink()
                    clear_segment_state(temp_file)
                    update_progress(0)
                raise NetworkError(t("文件大小或 MD5 校验失败: {name}", name=dest.name))
            except Exception as e:
                if isinstance(e, DownloadStalled):
                    note_stall(str(e))
                if attempt == 2:
                    emit_error(t("下载失败 {name}: {e}", name=dest.name, e=e))
                    return False
                time.sleep(1 + attempt)
    finally:
        session.exit()
        if progress and task_id is not None:
            progress.remove_task(task_id)
    return False


_WATCH_MIN_RATE = 16 * 1024


def _watch_stalls(session: DownloadSession, stop: threading.Event, interval: Optional[float] = None) -> None:
    """全局兜底：整批吞吐跌到历史峰值的零头时重建连接。

    单块停滞由 _StallGuard 判定；这里覆盖所有连接都在慢慢滴流的情形：每个块都「刚好
    高于阈值」，但整批吞吐已经是峰值的零头。阀值同样随峰值自适应，慢链路不会误判。
    """
    window = max(0.2, session.global_stall_seconds)
    step = interval if interval is not None else max(0.5, min(5.0, window / 4))
    samples = deque([(time.monotonic(), session.total_bytes())])
    peak = 0.0
    reported = False
    while not stop.wait(step):
        now = time.monotonic()
        total = session.total_bytes()
        samples.append((now, total))
        while len(samples) > 2 and now - samples[0][0] > window:
            samples.popleft()
        started, base = samples[0]
        span = now - started
        if span < window * 0.9:
            continue
        rate = (total - base) / span
        if rate >= max(_WATCH_MIN_RATE, peak * 0.05):
            peak = max(peak, rate)
            reported = False
            continue
        if not reported:
            logger.warning(
                t(
                    "下载停滞：最近 {seconds} 秒只有 {rate} KiB/s，正在重建连接；"
                    "本机网络与代理正常时，通常是 CDN 侧限速或线路中断",
                    seconds=f"{span:.0f}",
                    rate=f"{rate / 1024:.1f}",
                )
            )
            reported = True
        session.force_reconnect()
        # 重新计时：同一段无进展不要在下一个 tick 就重复判。
        samples = deque([(now, total)])


def batch_download(
    tasks: List[dict],
    progress: Optional[Progress] = None,
    max_workers: Optional[int] = None,
    on_verified: Optional[Callable[[Path, str], None]] = None,
    session: Optional[DownloadSession] = None,
) -> tuple:
    """
    并行下载任务列表

    Args:
        tasks: [{"url": ..., "path": ..., "size": ..., "md5": ..., "chunkInfos": ...}, ...]
        progress: 可选的Progress实例
        max_workers: 最大线程数；省略时取 download.workers
        on_verified: 每个文件落盘后回调 (dest, md5)，供调用方复用刚算出的摘要
        session: 下载会话；默认使用全局 session

    Returns:
        (failed_count, failed_names)
    """
    if not tasks:
        logger.info(t("没有文件需要下载"))
        return 0, []

    session = session or default_session
    if max_workers is None:
        max_workers = settings.get("download.workers")
    # 大小未知的任务（只在探测阶段）按 0 计。
    total_size = sum(int(t.get("size") or 0) for t in tasks)

    # 不传 progress 就不画进度条：渲染归 ui/，引擎不认识终端。
    with progress if progress is not None else nullcontext():
        overall_task = progress.add_task("Total Download", total=total_size) if progress is not None else None

        executor = ThreadPoolExecutor(max_workers=max_workers)
        futures = {}
        interrupted = False
        watchdog_stop = threading.Event()
        watchdog = threading.Thread(
            target=_watch_stalls, args=(session, watchdog_stop), daemon=True, name="download-watchdog"
        )
        watchdog.start()
        try:
            for task in tasks:
                future = executor.submit(
                    download_single_file,
                    task["url"],
                    task["path"],
                    task["size"],
                    progress,
                    overall_task,
                    expected_md5=task.get("md5"),
                    chunk_infos=task.get("chunkInfos"),
                    on_verified=on_verified,
                    session=session,
                )
                futures[future] = task.get("name", task["path"].name)

            failed = []
            try:
                for future in as_completed(futures):
                    name = futures[future]
                    if not future.result():
                        failed.append(name)
            except KeyboardInterrupt:
                # Ctrl-C 先置取消标志再取消未开始的任务，不等正在读网络的线程，
                # 否则用户还要再等一个 socket 超时。
                interrupted = True
                session.cancel()
                for future in futures:
                    future.cancel()
                raise
        finally:
            watchdog_stop.set()
            executor.shutdown(wait=not interrupted, cancel_futures=interrupted)

    return len(failed), failed


__all__ = [
    "DownloadSession",
    "DownloadSpaceError",
    "NetworkError",
    "available_disk_space",
    "batch_download",
    "cancel_all_download_sessions",
    "cancel_downloads",
    "check_space_requirement",
    "clear_segment_state",
    "default_session",
    "download_cancelled",
    "download_single_file",
    "format_bytes",
    "probe_range_support",
    "space_shortage",
    "sweep_stale_temp",
]
