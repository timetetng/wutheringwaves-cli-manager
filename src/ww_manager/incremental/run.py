"""一次 apply 的运行状态与统计。

这两个类以前一个散在管理器的实例字段里（`manager.applier`…），一个混在引擎文件中间。
它们都只描述「这一次应用做得怎么样」，和「怎么应用」无关，所以单独放：

* :class:`ApplyRun` —— 可变状态：用哪个补丁器、哪些 staging 输出已校验、升到哪个版本。
* :class:`ApplyStats` —— 只读累计：成功/跳过/失败组数、迁移数、用时。
"""

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class ApplyRun:
    """一次「应用增量包」的全部可变状态。

    以前这些字段直接挂在管理器上（`manager.applier`、`manager._apply_version_info`…），
    但它们的寿命只是「一次 apply」：`prepare_apply` 写、`migrate_outputs` 读，
    中途谁改了都看不出来，重跑一次还会继承上次的已验证记录。收在一个对象里后，
    生命周期是显式的：`prepare_apply` 新建一份，调用链带着它走。
    """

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
        self.success = 0
        self.skipped = 0
        self.failed = 0
        self.failed_groups: List[str] = []
        self.moved = 0
        self.reused = 0
        self._started = time.monotonic()

    def add(self, label: Optional[str], results: Dict[str, str]) -> None:
        if label and label not in self.packs:
            self.packs.append(label)
        self.groups += len(results)
        self.success += sum(1 for r in results.values() if r == "success")
        self.skipped += sum(1 for r in results.values() if r == "skipped")
        failed = [dest for dest, r in results.items() if r in ("failed", "partial_failed")]
        self.failed += len(failed)
        self.failed_groups += [f"{label}:{dest}" if label else dest for dest in failed]

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._started

    def describe(self) -> str:
        scope = " + ".join(self.packs) if self.packs else "增量包"
        if self.groups:
            merged = f"合并 成功={self.success} 跳过={self.skipped} 失败={self.failed}（{self.groups} 组）"
        else:
            merged = "无差分合并组"
        migrated = f"迁移 更新={self.moved} 已是目标版本={self.reused}"
        return f"{scope} 增量完成: {merged}；{migrated}（用时 {self.elapsed:.1f}s）"
