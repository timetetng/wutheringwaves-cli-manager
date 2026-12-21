"""调度：把下载与应用作业分给线程池，大作业先跑，并汇总进度。

- run_apply_jobs —— 应用阶段的线程池，作业为 (engine, group)。
- DownloadBatch —— 一条命令里的全部待下载资源（common + 画质包），
  共用一条进度条与一个线程池。
- StagingPipeline —— 下载期间并发生成 staging 输出的可选流水线。
"""

from __future__ import annotations

import logging
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from queue import Empty, Queue
from typing import TYPE_CHECKING, Any, Dict, List, NamedTuple, Optional, Sequence, Union

from rich.progress import Progress, TaskID

from ww_manager.base import settings
from ww_manager.base.download import DownloadSession, cancel_downloads
from ww_manager.base.errors import DiskSpaceError, WWError
from ww_manager.base.i18n import t
from ww_manager.ui.progress import (
    KIND_DOWNLOAD_OVERALL,
    GroupActivityTracker,
    StageActivityTracker,
    create_download_progress,
    emit_progress_log,
)

if TYPE_CHECKING:  # 只用于类型标注，避免和 engine 互相导入。
    from ww_manager.incremental.engine import IncrementalManager

logger = logging.getLogger("WW_Manager")


def apply_workers() -> int:
    """应用阶段的并行度，取设置项 apply.workers，小于 1 按 1 处理。"""
    return max(1, int(settings.get("apply.workers")))


def log_krpatch_paths(paths: Sequence[str], *, tag: str = "") -> None:
    """逐条输出去重后的 krpatch 展示路径，tag 供单包场景加包名前缀。"""
    for path in paths:
        logger.info(t("{tag}使用原生补丁器 krpatch: {path}", tag=tag, path=path))


def krpatch_display_paths(engines: Sequence["IncrementalManager"]) -> List[str]:
    """返回去重后的 krpatch 展示路径，优先相对游戏目录。"""
    paths: List[str] = []
    for engine in engines:
        if engine.run.applier != "krpatch" or engine.run.krpatch_path is None:
            continue
        try:
            path = engine.run.krpatch_path.relative_to(engine.game_folder).as_posix()
        except ValueError:
            path = str(engine.run.krpatch_path)
        if path not in paths:
            paths.append(path)
    return paths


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
    task = overall_task or progress.add_task(t("{tag}[bold cyan]应用增量包", tag=tag), total=len(jobs), kind="overall")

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

        emit("start", t("开始处理"))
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
            log_error(t("应用增量包异常: {e}", e=e))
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


class _DownloadJob(NamedTuple):
    engine: "IncrementalManager"
    kind: str
    dest: str
    path: Path
    size: int
    url: str
    expected_md5: Optional[str]


class _DownloadOutcome(NamedTuple):
    engine: "IncrementalManager"
    kind: str
    dest: str


class _StageStatus(NamedTuple):
    key: tuple[str, str]
    pack: str
    dest: str
    msg: str


class _StageLog(NamedTuple):
    msg: str


def _download_jobs(pairs: Sequence[tuple["IncrementalManager", Dict[str, Any]]]) -> List[_DownloadJob]:
    jobs: List[_DownloadJob] = []
    for engine, plan in pairs:
        for group, path, url, size, md5 in plan["patch_jobs"]:
            dest = group.get("dest") or ""
            jobs.append(_DownloadJob(engine, "patch", dest, path, int(size) if size else 0, url, md5))
        for task in plan["complete_jobs"]:
            jobs.append(
                _DownloadJob(
                    engine,
                    "complete",
                    task["dest"],
                    task["path"],
                    int(task.get("size") or 0),
                    task["url"],
                    task["md5"],
                )
            )
    return jobs


def _download_space_tasks(pairs: Sequence[tuple["IncrementalManager", Dict[str, Any]]]) -> List[dict]:
    return [{"path": job.path, "size": job.size or None} for job in _download_jobs(pairs)]


class _PipelineDownloadSession(DownloadSession):
    """预合并阶段独立下载会话：取消后不会被后续 enter 清除。"""

    def __init__(self) -> None:
        super().__init__()
        self._stopped = False

    def cancel(self) -> None:
        self._stopped = True
        super().cancel()

    def enter(self) -> None:
        super().enter()
        if self._stopped:
            super().cancel()


class StagingPipeline:
    """在下载期间并发生成 staging 输出的流水线，只修改下载缓存，不改游戏目录。"""

    def __init__(self, pairs: Sequence[tuple["IncrementalManager", Dict[str, Any]]]):
        self.pairs = pairs
        self.session = _PipelineDownloadSession()
        self.groups: Dict["IncrementalManager", Dict[str, Dict]] = {}
        self.total = 0
        self.done = 0
        self.failed = 0
        self.progress: Optional[Progress] = None
        self.view: Optional[StageActivityTracker] = None
        self.executor: Optional[ThreadPoolExecutor] = None
        self.futures: Dict[Any, tuple["IncrementalManager", str]] = {}
        self.messages: "Queue[Union[_StageStatus, _StageLog]]" = Queue()
        self.scheduled: set[tuple[str, str]] = set()

    def prepare(self) -> None:
        """预检空间并初始化各分包的补丁器；不可用时记录警告并保持空流水线。"""

        def skip_engine(engine: "IncrementalManager", err: Exception) -> None:
            logger.warning(t("无法准备预合并补丁（{pack}），本次只下载：{err}", pack=engine.result_key, err=err))

        groups_by_engine: Dict["IncrementalManager", List[Dict]] = {}
        staging_tasks: List[dict] = []
        for engine, _plan in self.pairs:
            try:
                groups = engine.get_group_infos()
                if not groups:
                    continue
                pending = engine.staged_groups_pending(groups)
                if not pending:
                    continue
                tasks = engine.staging_space_tasks(pending)
            except (WWError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                skip_engine(engine, e)
                continue
            groups_by_engine[engine] = pending
            staging_tasks.extend(tasks)
        if not groups_by_engine:
            return
        first_engine = next(iter(groups_by_engine))
        try:
            first_engine.check_download_space(_download_space_tasks(self.pairs) + staging_tasks)
        except (DiskSpaceError, OSError) as e:
            logger.warning(t("预检预合并补丁所需空间不足，本次只下载不预合并：{err}", err=e))
            return

        for engine, pending in groups_by_engine.items():
            try:
                prepared = engine.prepare_apply(label=engine.pack_name, warn_failures=True)
            except (WWError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                skip_engine(engine, e)
                continue
            pending_dests = {group.get("dest") for group in pending if isinstance(group, dict)}
            group_map = {}
            for group in prepared or []:
                dest = group.get("dest") if isinstance(group, dict) else None
                if isinstance(dest, str) and dest and dest in pending_dests:
                    group_map[dest] = group
            if not group_map:
                continue
            self.groups[engine] = group_map
            self.total += len(group_map)
        if not self.groups:
            return
        log_krpatch_paths(krpatch_display_paths(list(self.groups)))
        packs = ", ".join(
            t("{pack} {count} 组", pack=engine.result_key, count=len(groups)) for engine, groups in self.groups.items()
        )
        logger.info(t("已启用预合并补丁：{packs}", packs=packs))

    def attach(self, progress: Progress) -> None:
        self.progress = progress
        self.view = StageActivityTracker(progress, self.total)
        if self.groups:
            self.executor = ThreadPoolExecutor(max_workers=apply_workers())

    def schedule_cached(self) -> None:
        if self.executor is None:
            return
        pending_patch_dests = {
            engine: {payload[0].get("dest") for payload in plan["patch_jobs"]} for engine, plan in self.pairs
        }
        for engine, groups in self.groups.items():
            pending = pending_patch_dests.get(engine, set())
            for dest, group in groups.items():
                if dest not in pending:
                    self._submit(engine, group)

    def on_patch_done(self, engine: "IncrementalManager", dest: Optional[str]) -> None:
        if self.executor is None or dest is None:
            return
        group = self.groups.get(engine, {}).get(dest)
        if group is not None:
            self._submit(engine, group)

    def _submit(self, engine: "IncrementalManager", group: Dict) -> None:
        assert self.executor is not None
        dest = group.get("dest")
        if dest is None:
            return
        key = (engine.result_key, dest)
        if key in self.scheduled:
            return
        self.scheduled.add(key)
        pack = engine.result_key

        def status_callback(msg: str) -> None:
            self.messages.put(_StageStatus(key, pack, dest, msg))

        def log_warning(msg: str) -> None:
            self.messages.put(_StageLog(t("预合并补丁: {msg}", msg=msg)))

        def log_info(_msg: str) -> None:
            pass

        future = self.executor.submit(
            engine._apply_single_group,
            group,
            engine.download_dir,
            log_info,
            log_warning,
            log_warning,
            status_callback,
            mutate_game=False,
            session=self.session,
        )
        self.futures[future] = (engine, dest)
        self._update_summary()

    def poll(self, timeout: float) -> None:
        self._drain()
        if self.futures:
            done, _pending = wait(list(self.futures), timeout=timeout, return_when=FIRST_COMPLETED)
            for future in done:
                engine, dest = self.futures.pop(future)
                key = (engine.result_key, dest)
                try:
                    _group_dest, result = future.result()
                except Exception as e:
                    # 工作线程边界：预合并的任何异常都转成告警，不中断主下载流程。
                    self._emit_warning(t("预合并补丁异常 {dest}: {e}", dest=dest, e=e))
                    result = "failed"
                self._drain()
                if self.view is not None:
                    self.view.finish_group(key)
                if result in ("failed", "partial_failed"):
                    self.failed += 1
                    self._emit_warning(t("预合并补丁失败: {dest}；不影响下载，后续 --apply 会重试", dest=dest))
                self.done += 1
                self._update_summary()
        self._drain()
        self._update_summary()

    def finish(self) -> None:
        while self.futures:
            self.poll(0.2)
        self._drain()
        self._update_summary()

    def cancel(self) -> None:
        self.session.cancel()
        for future in self.futures:
            future.cancel()

    def shutdown(self, interrupted: bool) -> None:
        if self.executor is not None:
            self.executor.shutdown(wait=not interrupted, cancel_futures=interrupted)
            self.executor = None
        if self.view is not None:
            self.view.close()
            self.view = None

    def _update_summary(self) -> None:
        if self.view is None:
            return
        running = len(self.view.active)
        queued = max(0, len(self.scheduled) - self.done - running)
        self.view.update_summary(self.done, self.failed, running, queued)

    def _emit_warning(self, msg: str) -> None:
        if self.progress is None:
            logger.warning(msg)
        else:
            emit_progress_log(self.progress, "WARNING", msg)

    def _drain(self) -> None:
        while True:
            try:
                item = self.messages.get_nowait()
            except Empty:
                break
            if isinstance(item, _StageStatus):
                if self.view is not None:
                    self.view.update_group(item.key, item.pack, item.dest, item.msg)
            else:
                self._emit_warning(item.msg)


class DownloadBatch:
    """一次命令里的全部待下载资源：多个分包共用一条进度条与一个线程池，按作业大小降序提交。"""

    MAX_WORKERS = 8

    def __init__(self, engines: Sequence["IncrementalManager"], plans: Sequence[Dict[str, Any]]):
        if len(engines) != len(plans):
            raise ValueError(t("engines 与 plans 数量不一致"))
        self.pairs = list(zip(engines, plans, strict=True))
        self.patch_total = sum(p["patch_total"] for p in plans)
        self.patch_done = sum(p["patch_skipped"] for p in plans)
        self.complete_total = sum(p["complete_total"] for p in plans)
        self.complete_done = sum(p["complete_ready"] for p in plans)
        self.total_bytes = sum(p["total_bytes"] for p in plans)
        self.failed_patches: List[str] = []
        self.failed_complete_files: List[str] = []
        self.staging: Optional[StagingPipeline] = None

    def has_pending(self) -> bool:
        return any(p["patch_jobs"] or p["complete_jobs"] for _engine, p in self.pairs)

    def describe(self) -> str:
        parts = [t("增量包 {done}/{total}", done=self.patch_done, total=self.patch_total)]
        if self.complete_total:
            parts.append(t("完整文件 {done}/{total}", done=self.complete_done, total=self.complete_total))
        return t("下载资源 ({parts})", parts=t("，").join(parts))

    def _jobs(self) -> List[_DownloadJob]:
        jobs = _download_jobs(self.pairs)
        # 大作业先跑：否则最后只剩最大的几个在收尾。
        jobs.sort(key=lambda job: job.size, reverse=True)
        return jobs

    def run(self) -> bool:
        pipeline_enabled = bool(settings.get("incremental.pipeline_apply"))
        has_pending = self.has_pending()
        if not pipeline_enabled:
            logger.info(t("[实验性] 可使用 'ww config incremental.pipeline_apply true' 开启预下载同时预合并补丁功能"))
        if not has_pending and not pipeline_enabled:
            logger.info(t("无需下载，所有增量更新资源已在本地就绪"))
            return True

        n_patch = sum(len(p["patch_jobs"]) for _engine, p in self.pairs)
        n_complete = sum(len(p["complete_jobs"]) for _engine, p in self.pairs)
        if n_patch:
            size = sum(p["pending_patch_bytes"] for _engine, p in self.pairs) / 1024 / 1024
            logger.info(t("待下载: {count} 个增量包 ({size} MB)", count=n_patch, size=f"{size:.2f}"))
        if n_complete:
            size = sum(p["pending_complete_bytes"] for _engine, p in self.pairs) / 1024 / 1024
            logger.info(t("待下载完整文件: {count} 个 ({size} MB)", count=n_complete, size=f"{size:.2f}"))

        if pipeline_enabled:
            pipeline = StagingPipeline(self.pairs)
            pipeline.prepare()
            if pipeline.total:
                self.staging = pipeline
        if not has_pending and self.staging is None:
            logger.info(t("无需下载，所有增量更新资源已在本地就绪"))
            return True

        progress = create_download_progress()
        executor = ThreadPoolExecutor(max_workers=self.MAX_WORKERS)
        interrupted = False
        try:
            with progress:
                overall_task = progress.add_task(
                    self.describe(), total=self.total_bytes or None, kind=KIND_DOWNLOAD_OVERALL
                )
                if self.staging is not None:
                    self.staging.attach(progress)
                    self.staging.schedule_cached()
                futures: Dict[Any, _DownloadOutcome] = {}
                for job in self._jobs():
                    engine = job.engine
                    if job.kind == "patch":
                        future = executor.submit(
                            engine._download_file,
                            job.url,
                            job.path,
                            job.size,
                            job.expected_md5,
                            progress,
                            overall_task,
                        )
                        outcome = _DownloadOutcome(engine, "patch", job.dest)
                    else:
                        future = executor.submit(
                            engine._download_and_verify,
                            job.url,
                            job.path,
                            job.size,
                            job.expected_md5,
                            progress,
                            overall_task,
                            suppress_success_log=True,
                        )
                        outcome = _DownloadOutcome(engine, "complete", job.dest)
                    futures[future] = outcome

                try:
                    pending = set(futures)
                    while pending:
                        done, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                        for future in done:
                            outcome = futures[future]
                            engine, kind, dest = outcome.engine, outcome.kind, outcome.dest
                            try:
                                ok = bool(future.result())
                            except Exception as e:
                                emit_progress_log(progress, "ERROR", t("下载任务异常 {dest}: {e}", dest=dest, e=e))
                                ok = False
                            if ok:
                                if kind == "patch":
                                    self.patch_done += 1
                                    if self.staging is not None:
                                        self.staging.on_patch_done(engine, dest)
                                else:
                                    self.complete_done += 1
                            elif kind == "patch":
                                self.failed_patches.append(dest)
                            else:
                                self.failed_complete_files.append(dest)
                            if self.staging is not None:
                                self.staging.poll(0)
                            progress.update(overall_task, description=self.describe())
                        if self.staging is not None:
                            self.staging.poll(0)
                    if self.staging is not None:
                        self.staging.finish()
                except KeyboardInterrupt:
                    # 先让在飞的下载停手；未开始的任务直接取消，不等待 socket 超时。
                    interrupted = True
                    cancel_downloads()
                    for future in futures:
                        future.cancel()
                    if self.staging is not None:
                        self.staging.cancel()
                    raise
        finally:
            if self.staging is not None:
                self.staging.shutdown(interrupted)
            executor.shutdown(wait=not interrupted, cancel_futures=interrupted)

        if self.staging is not None and self.staging.failed:
            logger.warning(
                t(
                    "预合并补丁失败 {count} 个，不影响下载；后续 --apply 会重试",
                    count=self.staging.failed,
                )
            )
        if self.failed_patches:
            logger.error(t("增量包下载失败: {items}", items=self.failed_patches))
        if self.failed_complete_files:
            logger.error(t("完整文件下载失败: {items}", items=self.failed_complete_files))
        if self.failed_patches or self.failed_complete_files:
            return False

        if self.complete_total:
            logger.info(
                t(
                    "下载完成: 增量包 {patch_done}/{patch_total}, 完整文件 {file_done}/{file_total}",
                    patch_done=self.patch_done,
                    patch_total=self.patch_total,
                    file_done=self.complete_done,
                    file_total=self.complete_total,
                )
            )
        else:
            logger.info(t("增量包下载完成: {done}/{total}", done=self.patch_done, total=self.patch_total))
        return True
