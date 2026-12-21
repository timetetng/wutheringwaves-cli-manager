"""一次 apply 的运行状态与统计。

- ApplyRun —— 可变状态：选用哪个补丁器、已校验的 staging 输出、目标版本。
- ApplyStats —— 只读累计：成功/跳过/失败组数、迁移数、用时。
"""

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ww_manager.base.i18n import t


@dataclass
class ApplyRun:
    """一次「应用增量包」的全部可变状态，由 prepare_apply 新建并沿调用链传递。"""

    version_info: Dict[str, Any] = field(default_factory=dict)
    # "krpatch"（原生）或 "hpatchz"（wine）；由 prepare_apply 决定。
    applier: Optional[str] = None
    krpatch_path: Optional[Path] = None
    hpatchz_path: Optional[Path] = None
    _verified_staged: set = field(default_factory=set)
    _verified_lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def target_version(self) -> Optional[str]:
        """本次要升到的版本；版本文件里没写就是 None。"""
        return self.version_info.get("to_version")

    def mark_staged_verified(self, dest: str) -> None:
        """记录本次 apply 中已完成 MD5 校验的增量输出缓存。"""
        with self._verified_lock:
            self._verified_staged.add(dest)

    def is_staged_verified(self, dest: str) -> bool:
        """只看记录，不查文件；文件是否还在由调用方判。"""
        with self._verified_lock:
            return dest in self._verified_staged


class ApplyStats:
    """一次 apply 的合并统计。多个包共用一份，结束时只输出一次。"""

    def __init__(self) -> None:
        self.packs: List[str] = []
        self.groups = 0
        self.premerged = 0
        self.success = 0
        self.skipped = 0
        self.failed = 0
        self.failed_groups: List[str] = []
        self.deleted = 0
        self.moved = 0
        self.reused = 0
        self._started = time.monotonic()

    def remember_pack(self, label: Optional[str]) -> None:
        """登记参与本次 apply 的分包名，供汇总文案使用。"""
        if label and label not in self.packs:
            self.packs.append(label)

    def record_premerged(self, label: Optional[str], count: int) -> None:
        """记下已由预合并流水线准备好的差分组数。"""
        self.remember_pack(label)
        self.premerged += count

    def add(self, label: Optional[str], results: Dict[str, str]) -> None:
        self.remember_pack(label)
        self.groups += len(results)
        self.success += sum(1 for r in results.values() if r == "success")
        self.skipped += sum(1 for r in results.values() if r == "skipped")
        failed = [dest for dest, r in results.items() if r in ("failed", "partial_failed")]
        self.failed += len(failed)
        self.failed_groups += [f"{label}:{dest}" if label else dest for dest in failed]

    def record_migration_failure(self, label: Optional[str]) -> None:
        """登记迁移阶段失败的包，使汇总不再报告成功。"""
        self.remember_pack(label)
        self.failed += 1
        self.failed_groups.append(label or t("迁移"))

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._started

    def describe(self) -> str:
        scope = " + ".join(self.packs) if self.packs else t("增量包")
        if self.groups and self.premerged:
            merged = t(
                "已预合并 {premerged} 组，合并 成功={ok} 跳过={skip} 失败={fail}（{groups} 组）",
                premerged=self.premerged,
                ok=self.success,
                skip=self.skipped,
                fail=self.failed,
                groups=self.groups,
            )
        elif self.groups:
            merged = t(
                "合并 成功={ok} 跳过={skip} 失败={fail}（{groups} 组）",
                ok=self.success,
                skip=self.skipped,
                fail=self.failed,
                groups=self.groups,
            )
        elif self.premerged:
            merged = t("已预合并 {count} 组", count=self.premerged)
        else:
            merged = t("无差分合并组")
        migrated = t("迁移 更新={moved} 已是目标版本={reused}", moved=self.moved, reused=self.reused)
        elapsed = f"{self.elapsed:.1f}s"
        return t(
            "{scope} 增量完成: {merged}；{migrated}（{elapsed}）",
            scope=scope,
            merged=merged,
            migrated=migrated,
            elapsed=elapsed,
        )
