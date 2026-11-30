"""本地文件摘要缓存：按 (mtime_ns, ctime_ns, size) 判新鲜，命中不读盘。

缓存键是相对游戏根目录的路径，游戏目录整体搬走后依然有效。
"""

import json
import logging
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional

from ww_manager.base.verify import safe_file_md5

logger = logging.getLogger("WW_Manager")


class MD5Cache:
    def __init__(self, cache_path: Path, game_root: Path):
        self.cache_path = cache_path
        self.game_root = game_root
        self.cache: Dict[str, Dict[str, Any]] = self._load()
        self._updated = False
        self._lock = threading.Lock()
        self._absorbed: list[Path] = []

    def absorb(self, paths: Iterable[Path]) -> int:
        """把旧的分档位摘要文件并入这本缓存，下次 save 成功后删除旧文件。

        两份存储都是同一格式、同一个相对路径键；合并时已有的条目优先。
        """
        merged = 0
        for raw in paths:
            path = Path(raw)
            if path == self.cache_path or not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict):
                with self._lock:
                    for rel, entry in data.items():
                        if isinstance(entry, dict) and rel not in self.cache:
                            self.cache[rel] = entry
                            merged += 1
            self._absorbed.append(path)
        if merged:
            self._updated = True
        return merged

    def _load(self) -> Dict[str, Any]:
        if self.cache_path.exists():
            try:
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, dict) else {}
            except Exception:
                return {}
        return {}

    def save(self) -> None:
        if not self._updated:
            return
        try:
            # 缓存文件现在位于 .ww_manager/ 下，首安装或迁移未完成时目录可能还不存在。
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump(self.cache, f, indent=2)
            logger.debug("MD5 缓存已保存")
        except Exception as e:
            logger.error(f"保存 MD5 缓存失败: {e}")
            return
        for path in self._absorbed:
            with suppress(OSError):
                path.unlink()
        self._absorbed.clear()

    def get(self, file_path: Path, *, on_bytes: Optional[Callable[[int], None]] = None) -> Optional[str]:
        """取摘要：命中缓存直接返回，未命中则现算（现算时按块回报 on_bytes，供进度条使用）。"""
        if not file_path.exists():
            return None

        try:
            rel_path = str(file_path.relative_to(self.game_root)).replace("\\", "/")
        except ValueError:
            rel_path = file_path.name

        stat = file_path.stat()
        mtime = stat.st_mtime

        with self._lock:
            if rel_path in self.cache:
                data = self.cache[rel_path]
                if (
                    isinstance(data, dict)
                    and data.get("mtime_ns") == stat.st_mtime_ns
                    and data.get("ctime_ns") == stat.st_ctime_ns
                    and data.get("size") == stat.st_size
                ):
                    return data.get("md5")

        new_md5 = self._calculate_md5(file_path, on_bytes=on_bytes)
        if new_md5:
            with self._lock:
                self.cache[rel_path] = {
                    "mtime": mtime,
                    "mtime_ns": stat.st_mtime_ns,
                    "ctime_ns": stat.st_ctime_ns,
                    "size": stat.st_size,
                    "md5": new_md5,
                }
                self._updated = True
        return new_md5

    def _calculate_md5(self, file_path: Path, *, on_bytes: Optional[Callable[[int], None]] = None) -> Optional[str]:
        logger.debug(f"计算 MD5: {file_path.name}")
        digest = safe_file_md5(file_path, on_bytes=on_bytes)
        if digest is None:
            logger.error(f"计算 MD5 错误 {file_path}")
        return digest

    def set(self, file_path: Path, md5: str) -> None:
        """写入已知摘要：下载器落盘时算过的那个，登记前就不必再读一遍大盘。"""
        try:
            stat = file_path.stat()
        except OSError:
            return
        try:
            rel_path = str(file_path.relative_to(self.game_root)).replace("\\", "/")
        except ValueError:
            rel_path = file_path.name
        with self._lock:
            self.cache[rel_path] = {
                "mtime": stat.st_mtime,
                "mtime_ns": stat.st_mtime_ns,
                "ctime_ns": stat.st_ctime_ns,
                "size": stat.st_size,
                "md5": md5.lower(),
            }
            self._updated = True

    def drop_where(self, predicate: Callable[[str], bool]) -> int:
        """删掉所有满足条件的摘要键，返回删除条数。"""
        with self._lock:
            keys = [key for key in self.cache if predicate(key)]
            for key in keys:
                del self.cache[key]
            if keys:
                self._updated = True
        return len(keys)

    def clear(self, file_path: Path) -> None:
        try:
            rel_path = str(file_path.relative_to(self.game_root)).replace("\\", "/")
            with self._lock:
                if rel_path in self.cache:
                    del self.cache[rel_path]
                    self._updated = True
        except ValueError:
            pass
