"""调度：把下载与应用作业分给线程池，大作业先跑，并汇总进度。

- run_apply_jobs —— 应用阶段的线程池，作业为 (engine, group)。
- DownloadBatch —— 一条命令里的全部待下载资源（common + 画质包），
  共用一条进度条与一个线程池。
"""

import logging
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence

from rich.progress import Progress, TaskID

from ww_manager.base import settings
from ww_manager.base.download import cancel_downloads
from ww_manager.ui.progress import (
    GroupActivityTracker,
    create_download_progress,
    emit_progress_log,
)

if TYPE_CHECKING:  # 只用于类型标注，避免和 engine 互相导入。
    from ww_manager.incremental.engine import IncrementalManager

logger = logging.getLogger("WW_Manager")


def apply_workers() -> int:
    """应用阶段的并行度，取设置项 apply.workers，小于 1 按 1 处理。"""
    return max(1, int(settings.get("apply.workers")))


def run_apply_jobs(
    jobs: List[tuple],
    progress: Progress,
    tracker: "GroupActivityTracker",
    overall_task: Optional[TaskID] = None,
    tag: str = "",
) -> Dict[str, Dict[str, str]]:
    """在共享进度条上应用 (engine, group) 作业，返回按分包聚合的结果。

    作业列表可以同时包含 common 与画质包：排序由调用方负责，这里只调度。
    """
    results: Dict[str, Dict[str, str]] = {}
    if not jobs:
        return results
    max_workers = max(1, min(apply_workers(), len(jobs)))
    own_task = overall_task is None
    task = overall_task or progress.add_task(f"{tag}[bold cyan]应用增量包", total=len(jobs), kind="overall")

    def apply_wrapper(engine: "IncrementalManager", group: Dict) -> tuple:
        dest = group.get("dest")

        def emit(kind: str, msg: Optional[str] = None):
            tracker.push(kind, dest, msg)

        def emit_log(level: str, msg: str):
            tracker.push("log", level, msg)

        def update_status(msg: str):
            emit("status", msg)

        def log_info(_msg):
            # 普通成功日志不在 Rich 进度条期间输出，避免刷屏。
            pass

        def log_warning(msg):
            emit_log("WARNING", msg)

        def log_error(msg):
            emit_log("ERROR", msg)

        emit("start", "开始处理")
        try:
            group_dest, result = engine._apply_single_group(
                group,
                engine.download_dir,
                log_info,
                log_warning,
                log_error,
                update_status,
            )
            return engine, group_dest, result
        except Exception as e:
            log_error(f"应用增量包异常: {e}")
            return engine, dest, "failed"
        finally:
            emit("finish")

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(apply_wrapper, engine, group): (engine, group) for engine, group in jobs}
        pending = set(futures)
        while pending:
            done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
            tracker.drain()

            for future in done:
                engine, dest, result = future.result()
                results.setdefault(engine.result_key, {})[dest] = result
                progress.update(task, advance=1)

            tracker.drain()

    if own_task:
        progress.remove_task(task)
    return results


class DownloadBatch:
    """一次命令里的全部待下载资源：多个分包共用一条进度条与一个线程池，按作业大小降序提交。"""

    MAX_WORKERS = 8

    def __init__(self, engines: Sequence["IncrementalManager"], plans: Sequence[Dict[str, Any]]):
        if len(engines) != len(plans):
            raise ValueError("engines 与 plans 数量不一致")
        self.pairs = list(zip(engines, plans, strict=True))
        self.patch_total = sum(p["patch_total"] for p in plans)
        self.patch_done = sum(p["patch_skipped"] for p in plans)
        self.complete_total = sum(p["complete_total"] for p in plans)
        self.complete_done = sum(p["complete_ready"] for p in plans)
        self.total_bytes = sum(p["total_bytes"] for p in plans)
        self.failed_patches: List[str] = []
        self.failed_complete_files: List[str] = []

    def has_pending(self) -> bool:
        return any(p["patch_jobs"] or p["complete_jobs"] for _engine, p in self.pairs)

    def describe(self) -> str:
        parts = [f"增量包 {self.patch_done}/{self.patch_total}"]
        if self.complete_total:
            parts.append(f"完整文件 {self.complete_done}/{self.complete_total}")
        return f"下载资源 ({'，'.join(parts)})"

    def _jobs(self) -> List[tuple]:
        jobs = []
        for engine, plan in self.pairs:
            for payload in plan["patch_jobs"]:
                jobs.append((engine, "patch", payload[3] or 0, payload))
            for task in plan["complete_jobs"]:
                jobs.append((engine, "complete", task.get("size") or 0, task))
        # 大作业先跑：否则最后只剩最大的几个在收尾。
        jobs.sort(key=lambda job: job[2], reverse=True)
        return jobs

    def run(self) -> bool:
        if not self.has_pending():
            logger.info("无需下载，所有增量更新资源已在本地就绪")
            return True

        n_patch = sum(len(p["patch_jobs"]) for _engine, p in self.pairs)
        n_complete = sum(len(p["complete_jobs"]) for _engine, p in self.pairs)
        if n_patch:
            size = sum(p["pending_patch_bytes"] for _engine, p in self.pairs) / 1024 / 1024
            logger.info(f"待下载: {n_patch} 个增量包 ({size:.2f} MB)")
        if n_complete:
            size = sum(p["pending_complete_bytes"] for _engine, p in self.pairs) / 1024 / 1024
            logger.info(f"待下载完整文件: {n_complete} 个 ({size:.2f} MB)")

        progress = create_download_progress()
        executor = ThreadPoolExecutor(max_workers=self.MAX_WORKERS)
        interrupted = False
        try:
            with progress:
                overall_task = progress.add_task(self.describe(), total=self.total_bytes or None)
                futures = {}
                for engine, kind, _size, payload in self._jobs():
                    if kind == "patch":
                        group, path, url, size, md5 = payload
                        future = executor.submit(engine._download_file, url, path, size, md5, progress, overall_task)
                        futures[future] = ("patch", group.get("dest"))
                    else:
                        future = executor.submit(
                            engine._download_and_verify,
                            payload["url"],
                            payload["path"],
                            payload["size"],
                            payload["md5"],
                            progress,
                            overall_task,
                        )
                        futures[future] = ("complete", payload["dest"])

                try:
                    for future in as_completed(futures):
                        kind, dest = futures[future]
                        try:
                            ok = bool(future.result())
                        except Exception as e:
                            emit_progress_log(progress, "ERROR", f"下载任务异常 {dest}: {e}")
                            ok = False
                        if ok:
                            if kind == "patch":
                                self.patch_done += 1
                            else:
                                self.complete_done += 1
                        elif kind == "patch":
                            self.failed_patches.append(dest)
                        else:
                            self.failed_complete_files.append(dest)
                        progress.update(overall_task, description=self.describe())
                except KeyboardInterrupt:
                    # 先让在飞的下载停手；未开始的任务直接取消，不等待 socket 超时。
                    interrupted = True
                    cancel_downloads()
                    for future in futures:
                        future.cancel()
                    raise
        finally:
            executor.shutdown(wait=not interrupted, cancel_futures=interrupted)

        if self.failed_patches:
            logger.error(f"增量包下载失败: {self.failed_patches}")
        if self.failed_complete_files:
            logger.error(f"完整文件下载失败: {self.failed_complete_files}")
        if self.failed_patches or self.failed_complete_files:
            return False

        if self.complete_total:
            logger.info(
                f"下载完成: 增量包 {self.patch_done}/{self.patch_total}, "
                f"完整文件 {self.complete_done}/{self.complete_total}"
            )
        else:
            logger.info(f"增量包下载完成: {self.patch_done}/{self.patch_total}")
        return True
