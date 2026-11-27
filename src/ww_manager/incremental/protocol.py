"""增量包的索引协议：patchConfig 解析、URL 拼接、分组大小。

这里只有纯函数——给定 index / 版本 / cdn 就能算出结果，不碰网络也不读磁盘，
所以测试可以直接打这一层，不必先起一个 `IncrementalManager`。
引擎里的同名方法只是把自身字段接上来。
"""

import logging
from typing import Dict, List, Optional
from urllib.parse import quote

logger = logging.getLogger("WW_Manager")


def merge_patch_configs(predownload_config: Dict, default_config: Dict) -> List[Dict]:
    """合并 predownload 与 default 两个来源的 patchConfig，同一版本以 predownload 为准。"""
    configs: List[Dict] = []
    predownload = predownload_config.get("patchConfig", []) or []
    configs.extend(predownload)
    default = default_config.get("patchConfig", []) or []
    predownload_versions = {p.get("version") for p in predownload}
    configs.extend(p for p in default if p.get("version") not in predownload_versions)
    return configs


def pick_patch(configs: List[Dict], current_version: Optional[str]) -> Optional[Dict]:
    """挑出与当前版本对应的那条 patchConfig；没有就是 None（不猜、不降级）。"""
    if not configs or not current_version:
        return None
    return next((p for p in configs if p.get("version") == current_version), None)


def build_index_url(cdn_base: str, patch_info: Dict) -> Optional[str]:
    """patchConfig 里的 indexFile 相对路径 → 完整 URL。"""
    index_file_path = patch_info.get("indexFile")
    if not index_file_path:
        return None
    return f"{cdn_base}/{index_file_path.lstrip('/')}"


def build_krpdiff_url(
    cdn_base: str,
    krpdiff_name: str,
    *,
    patch_info: Optional[Dict],
    default_base_url: str,
) -> str:
    """krpdiff 的下载地址：优先补丁自己的 baseUrl，其次 default 的，最后按老约定猜。

    3.8 把补丁与完整文件分到不同目录，所以这三层的顺序不能倒。
    """
    for base in ((patch_info or {}).get("baseUrl", ""), default_base_url):
        if base:
            return f"{cdn_base}/{base.strip('/')}/{quote(krpdiff_name, safe='/:')}"
    return f"{cdn_base}/resources/{quote(krpdiff_name, safe='/:')}"


def group_size(group: Dict) -> int:
    """输出总量，用作「大组先跑」的排序键。

    真实 index 的 groupInfos 没有 size 字段，只看 dstFiles[0] 的话，多文件组的
    首个文件往往只有 0.1 MiB，1–2 GiB 的组会被排到最后，收尾时只剩它单独在跑。
    """
    if group.get("size"):
        return int(group["size"])
    for key in ("dstFiles", "srcFiles"):
        total = sum(int(f.get("size") or 0) for f in group.get(key) or [])
        if total:
            return total
    return 0


def join_resource_url(cdn_base: str, res_base: str, dest: str) -> str:
    """资源文件的完整 URL；dest 里的路径分隔符保持原样。"""
    return f"{cdn_base}/{res_base}/{quote(dest, safe='/:')}"


def resource_base_for_item(item: Dict, fallback_base: Optional[str]) -> Optional[str]:
    """单个资源文件的前缀：自己带 fromFolder 就用它，否则用调用方给的兜底。"""
    item_base = item.get("fromFolder")
    if item_base:
        return item_base.rstrip("/")
    if fallback_base:
        return fallback_base.rstrip("/")
    return None
