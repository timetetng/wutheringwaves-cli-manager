"""英文文案表：换服与差分缓存（ww_manager/commands/checkout/）。"""

MESSAGES: dict[str, str] = {
    "读取 {src} / {dst} 服资源 index...": "Reading the {src} / {dst} resource index...",
    "当前已在 {dst} 服，无需切换差异文件": "Already on {dst}; no diff files to switch",
    "检测到强制同步，执行全量校验同步...": "Force sync requested; running a full verified sync...",
    "缓存应用未完成，退回原有流程: {e}": "Cache apply did not finish, falling back to the download path: {e}",
    "非差异缓存适用(国际服)": "diff cache not applicable (global)",
    "强制同步": "force sync",
    "{src} -> {dst}: {label}，执行全量校验同步...": "{src} -> {dst}: {label}; running a full verified sync...",
    "--cache-mode 仅在国际服切换时生效，本次不修改默认": (
        "--cache-mode only applies when switching to or from global; the saved default is unchanged"
    ),
    "无法下载 {tier} 档位清单": "Unable to download the {tier} tier manifest",
    "无法获取 {server} 服启动器配置信息": "Unable to read the {server} launcher config",
    "无法下载 {server} 服文件清单": "Unable to download the {server} file index",
    "读取 {server} 服 {tier} 档位清单失败，本次只切换公共资源: {e}": (
        "Could not read the {server} {tier} tier manifest; only common resources are switched this time: {e}"
    ),
    "{server} 服未提供 {tier} 档位清单，本次只切换公共资源": (
        "The {server} channel does not provide a {tier} tier manifest; only common resources are switched this time"
    ),
    "{tier} 档位包未纳入本次切换，已标记未完成；请运行 ww sync 补齐": (
        "The {tier} tier package was not part of this switch and is marked incomplete; run ww sync to finish it"
    ),
    "检测到大版本更新 {old} -> {new}，重置差异缓存...": (
        "Major version changed {old} -> {new}; resetting the diff cache..."
    ),
    "分析 {src} ↔ {dst} 差异: 共享 {same}，差异 {diff}，仅 {src} 存在 {only}": (
        "Diffing {src} ↔ {dst}: {same} shared, {diff} different, {only} only in {src}"
    ),
    "切换完成: 本地恢复 {restored}，下载 {downloaded}，隔离 {isolated}，共享 {same}": (
        "Switch complete: {restored} restored locally, {downloaded} downloaded, {isolated} isolated, {same} shared"
    ),
    "读取差异缓存清单失败，将重建: {e}": "Could not read the diff cache manifest, rebuilding: {e}",
    "保存差异缓存清单失败: {e}": "Could not save the diff cache manifest: {e}",
    "差异缓存已重置: {path}": "Diff cache reset: {path}",
    "重置差异缓存失败: {e}": "Could not reset the diff cache: {e}",
    "已备份源服版本: {dest} -> {cache}": "Backed up the source version: {dest} -> {cache}",
    "隔离源服文件失败 {path}: {e}": "Could not isolate the source-only file {path}: {e}",
    "已隔离仅 {src} 存在的文件: {dest}": "Isolated a file that only exists in {src}: {dest}",
    "待下载差异文件: {count} 个，{size} MiB": "Diff files to download: {count}, {size} MiB",
    "差异资源下载失败，未登记服务器切换；请重试": "Diff resources failed to download; the switch was not recorded. Retry please",
    # delta.py
    "读取本地文件失败: {path}": "Unable to read the local file: {path}",
    "目标服探测超时": "Probing the target server timed out",
    "本地文件尾部长度与目标不一致": "The local file tail length does not match the target",
    "补丁区间格式损坏": "Patch ranges are malformed",
    "补丁区间编码损坏: {e}": "Patch range encoding is corrupt: {e}",
    "补丁改写了文件长度，放弃补丁 {path}": "The patch changes the file length; discarding it for {path}",
    "本地摘要与补丁源不符，放弃补丁 {path}": "Local checksum does not match the patch source; discarding it for {path}",
    "本地文件不是补丁写成时的版本，放弃补丁 {path}": (
        "The local file is not the version the patch was built from; discarding it for {path}"
    ),
    "补丁结构损坏，改整文件下载 {path}: {e}": (
        "Patch structure is corrupt, falling back to a full download for {path}: {e}"
    ),
    "补丁源字节与本地文件不符": "The patch source bytes do not match the local file",
    "补丁写入后摘要不符，放弃补丁 {path}": "Checksum mismatch after applying the patch; discarding it for {path}",
    "补丁应用失败，改整文件下载 {path}: {e}": "Patch apply failed, falling back to a full download for {path}: {e}",
    "差异过大，放弃补丁: {dest} 差异 {diff} MiB / 文件 {size} MiB": (
        "Diff too large, discarding the patch: {dest} differs by {diff} MiB of {size} MiB"
    ),
    "分析差异: {dest} 仅 {bytes} 字节不同": "Diffing: {dest} differs by {bytes} bytes only",
    "快照失败，无法本地差分 {dest}: {e}": "Snapshot failed, cannot diff locally for {dest}: {e}",
    "本地差分已缓存: {dest} 仅 {bytes} 字节不同": ("Local diff cached: {dest} differs by {bytes} bytes only"),
    "下载后本地差分失败 {dest}: {e}": "Local diff after download failed for {dest}: {e}",
    "完整缓存恢复失败，改整文件下载 {path}: {e}": (
        "Could not restore the full cache, falling back to a full download for {path}: {e}"
    ),
    "完整缓存写入失败，保留补丁模式 {dest}: {e}": (
        "Could not write the full cache, keeping patch mode for {dest}: {e}"
    ),
    "本地复用失败，改为下载 {name}: {e}": "Local reuse failed, downloading {name} instead: {e}",
    "资源 CDN: {host}（{speed} MiB/s）": "Resource CDN: {host} ({speed} MiB/s)",
    "{src} -> {dst}: 应用缓存中...（{cached}/{count} 个差异文件已有缓存）": (
        "{src} -> {dst}: applying the cache... ({cached}/{count} diff files already cached)"
    ),
    "{src} -> {dst}: 首次切换，正在校验本地文件并建立缓存...": (
        "{src} -> {dst}: first switch, verifying local files and building the cache..."
    ),
    "{count} 个文件还没有{server}的本地副本，本次会存一份，切回来时不用重新下载": (
        "{count} files have no local copy for {server}; one is stored this time so switching back needs no download"
    ),
    "校验本地文件": "Verifying local files",
    "校验完成: 本地摘要已就绪，开始处理 {count} 个差异文件...": (
        "Verification done: local checksums are ready, processing {count} diff files..."
    ),
    "处理差异": "Processing diffs",
    "处理差异 {index}/{count}: {dest}": "Processing diff {index}/{count}: {dest}",
    "开始探测目标服差异: {count} 个文件...": "Probing target server diffs: {count} files...",
    "探测目标服差异": "Probing target diffs",
    "探测目标服差异: {dest}": "Probing target diff: {dest}",
    "补丁缓存写入失败，直接应用 {dest}: {e}": ("Could not write the patch cache, applying directly for {dest}: {e}"),
    "目标服探测失败 {count} 个，已转整文件下载（首个: {dest}: {error}）": (
        "Probing the target server failed for {count} files; falling back to full downloads (first: {dest}: {error})"
    ),
    "目标服探测失败 {dest}: {error}": "Probing the target server failed for {dest}: {error}",
    "处理完成: 已就绪 {ready}，缓存可用 {cached}（完整 {full}，补丁 {patch}），待下载 {pending}": (
        "Processing done: {ready} ready, {cached} usable from cache ({full} full, {patch} patched), {pending} to download"
    ),
    "补丁应用异常，改整文件下载 {dest}: {e}": (
        "Patch apply raised an error, falling back to a full download for {dest}: {e}"
    ),
    "应用差分": "Applying diffs",
    "应用差分: {dest}": "Applying diff: {dest}",
    "补丁应用失败 {count} 个，改整文件下载（首个: {dest}）": (
        "{count} patches failed to apply; falling back to full downloads (first: {dest})"
    ),
    "下载后本地差分: {count} 个文件改存补丁": ("Local diff after download: {count} files stored as patches instead"),
    "切换完成: 缓存恢复 {restored}，下载 {downloaded}，隔离 {isolated}": (
        "Switch complete: {restored} from cache, {downloaded} downloaded, {isolated} isolated"
    ),
    "已为{server}保存 {patch} 个差异补丁、{full} 个完整文件": (
        "Saved {patch} diff patches and {full} full files for {server}"
    ),
    "切回{server}时仍需重新下载 {count} 个文件（约 {size} GiB）": (
        "Switching back to {server} still requires downloading {count} files (about {size} GiB)"
    ),
    "缓存 manifest 写入失败，不影响已完成的切换: {e}": (
        "Could not write the cache manifest; the finished switch is unaffected: {e}"
    ),
}
