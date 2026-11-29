"""两份资源清单的差异集合，纯函数。"""

from typing import Dict, List, Tuple


def compute_diff_sets(src_res: List[Dict], dst_res: List[Dict]) -> Tuple[List[str], List[str], List[str]]:
    """对比两服文件清单，返回 (same, diff_or_new, only_src)。

    - same：两服同名且 md5 相同；
    - diff_or_new：目标服需要的版本（同名 md5 不同，或仅目标服存在）；
    - only_src：仅源服存在，切到目标服后应隔离。

    三个列表均按 dest 排序。
    """
    src_map = {i["dest"]: i for i in src_res}
    dst_map = {i["dest"]: i for i in dst_res}
    same: List[str] = []
    diff_or_new: List[str] = []
    only_src: List[str] = []
    for dest in sorted(set(src_map) | set(dst_map)):
        source = src_map.get(dest)
        target = dst_map.get(dest)
        if target is None:
            only_src.append(dest)
        elif source is None or source["md5"] != target["md5"]:
            diff_or_new.append(dest)
        else:
            same.append(dest)
    return same, diff_or_new, only_src
