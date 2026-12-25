"""英文文案表：命令流程提示（ww_manager/commands/）。"""

MESSAGES: dict[str, str] = {
    # --- game/tiers.py ---
    "流畅": "Smooth",
    "高清": "High",
    "极致": "Ultra",
    "已安装": "installed",
    "更新未完成": "update unfinished",
    "未登记/不完整": "unregistered/incomplete",
    "未安装": "not installed",
    "无效的资源档位: {tier} (可选: {choices})": "Invalid resource tier: {tier} (choices: {choices})",
    # --- commands/status.py ---
    "{current} → {latest}（可更新：ww update）": "{current} → {latest} (update available: ww update)",
    "未选择": "not selected",
    "（更新未完成，运行 ww sync 补齐）": " (update unfinished, run ww sync to complete it)",
    "目录": "Directory",
    "服务器": "Server",
    "未知": "unknown",
    "游戏版本": "Game version",
    "当前默认档位": "Default tier",
    "磁盘": "Disk",
    "可用 {free} / .ww_manager {cache}": "Free {free} / .ww_manager {cache}",
    "工具版本": "Tool version",
    "档位": "Tier",
    "安装情况": "State",
    "版本": "Version",
    "默认": "Default",
    "本地安装记录；校验并修复：ww resource <tier>": "Local install records; verify and repair with: ww resource <tier>",
    # --- commands/update.py ---
    "源码更新失败: {err}": "Source update failed: {err}",
    "源码仓库有未提交改动，已取消更新: {repo}": "Source repo has uncommitted changes; update cancelled: {repo}",
    "源码更新超时: {command}": "Source update timed out: {command}",
    "yay 更新失败: {err}": "yay update failed: {err}",
    "uv 更新失败: {err}": "uv update failed: {err}",
    # --- commands/incremental.py ---
    "未找到当前档位的分包更新计划，请先运行 ww incremental": (
        "No package update plan for the current tier; run ww incremental first"
    ),
    "增量更新应用失败: {err}": "Failed to apply the incremental update: {err}",
    "没有所选档位的分包更新记录，请使用 ww resource <tier> 全量校验": (
        "No package update record for this tier; use ww resource <tier> for a full check"
    ),
    "校验失败: {err}": "Verification failed: {err}",
    # --- commands/sync.py ---
    "准备下载 {server} 服 {tier} 客户端到: {path}": "Preparing to download the {server} client ({tier}) to: {path}",
    "{server} 服完整客户端下载完毕！": "The full {server} client download is complete.",
    "无法获取资源路径配置 (resourcesBasePath 和 baseUrl 均为空)": (
        "Cannot resolve the resource path (both resourcesBasePath and baseUrl are empty)"
    ),
    "渠道未提供 {tier} 档位清单，本次只校验公共资源": (
        "This channel has no {tier} manifest; checking common resources only"
    ),
    "正在校验文件 (可能需要几分钟)...": "Verifying files (this can take a few minutes)...",
    "清单与文件大小自上次校验后未变化，跳过哈希复核（--recheck 强制全量）": (
        "Manifests and file sizes are unchanged since the last check; skipping the hash pass "
        "(--recheck forces a full one)"
    ),
    "非法基础资源路径: {dest}": "Invalid base resource path: {dest}",
    "校验游戏文件": "Verifying game files",
    "校验失败: {dest}": "Verification failed: {dest}",
    "基础资源下载失败，未更新版本记录；请重跑下载命令或 ww sync": (
        "Base resource download failed and version records were not updated; rerun the download command or ww sync"
    ),
    "基础资源校验通过，无需下载。": "Base resources verified; nothing to download.",
    "下载失败，未更新版本记录；请重跑下载命令或 ww sync": (
        "Download failed and version records were not updated; rerun the download command or ww sync"
    ),
    "复核下载文件": "Re-checking downloaded files",
    "基础资源校验失败: {dest}；请重跑下载命令或 ww sync": (
        "Base resource verification failed: {dest}; rerun the download command or ww sync"
    ),
    "组合安装未完成，请重跑原 download/sync 命令续传: {err}": (
        "The combined install did not finish; rerun the original download/sync command to resume: {err}"
    ),
    "已清理已从 manifest 移除的旧文件: {path}": "Removed a stale file dropped from the manifest: {path}",
    "清理旧文件失败 {path}: {err}": "Failed to remove the stale file {path}: {err}",
    "清理完成: 共删除 {count} 个已废弃文件": "Cleanup finished: removed {count} obsolete files",
    # --- commands/resource.py ---
    "当前档位已被移除，请先运行 ww resource <tier> 选择档位": (
        "The current tier has been removed; run ww resource <tier> to choose one"
    ),
    "校验 {tier} 档位": "Verifying the {tier} tier",
    "正在读取各档位清单与本地文件，首次可能需要一些时间...": (
        "Reading each tier's manifest and local files; the first run can take a while..."
    ),
    "已选定 {tier} 为默认档位（没有重新校验）；启动游戏时用 -krqlv={tier_arg}": (
        "Selected {tier} as the default tier without re-verifying; the game still needs -krqlv={tier_arg}"
    ),
    "资源档位配置必须为 JSON 对象": "The resource tier config must be a JSON object",
    "resourcePacks 必须为 JSON 对象": "resourcePacks must be a JSON object",
    "bundles 档位登记配置错误": "Invalid tier registration in bundles",
    "当前渠道不提供 {tier} 档位包，可用: {packs}": (
        "This channel does not provide the {tier} tier; available: {packs}"
    ),
    "无": "none",
    "档位配置必须为 JSON 对象": "The tier config must be a JSON object",
    "档位版本、资源路径或清单地址为空": "The tier version, resource path or manifest address is empty",
    "没有可用的 CDN 节点": "No CDN node is available",
    "档位配置错误: {err}": "Invalid tier config: {err}",
    "无法下载资源档位清单": "Cannot download the resource tier manifest",
    "正在校验 {tier} v{version}: {count} 个文件": "Verifying {tier} v{version}: {count} files",
    "{failed} 个文件下载失败，{tier} 档位未完成；请重跑 ww resource {tier} 续传": (
        "{failed} files failed to download and the {tier} tier is incomplete; rerun ww resource {tier} to resume"
    ),
    "复核 {tier} 档位": "Re-checking the {tier} tier",
    "档位文件校验失败: {dest}": "Tier file verification failed: {dest}",
    "{tier} 档位已校验，设为工具当前档位。启动游戏时用 -krqlv={tier_arg}。": (
        "The {tier} tier is verified and set as the tool's current tier. The game still needs -krqlv={tier_arg}."
    ),
    "已清理档位旧文件: {path}": "Removed a stale tier file: {path}",
    "清理档位旧文件失败 {path}: {err}": "Failed to remove the stale tier file {path}: {err}",
    "移除档位版本标记失败: {err}": "Failed to remove the tier version marker: {err}",
    "删除 {tier} 档位失败: {err}": "Failed to delete the {tier} tier: {err}",
    "共 {size}（{files} 个文件，含各服缓存副本）": (
        "{size} in total ({files} files, including per-server cache copies)"
    ),
    "，实际释放 {size}": ", {size} actually freed",
    "已移除 {tier} 档位，{detail}": ("Removed the {tier} tier, {detail}; other tiers and base resources are unchanged"),
    "已移除 {tier} 档位": ("Removed the {tier} tier; other tiers and base resources are unchanged"),
    "档位 {tiers} 未与版本 {version} 同步；请用 ww resource 查看，ww resource <tier> 校验修复": (
        "Tiers {tiers} are not confirmed in sync with base version {version}; "
        "run ww resource to inspect and ww resource <tier> to repair"
    ),
    # --- commands/clean.py ---
    "无可删除内容": "Nothing to delete",
    "{files} 个文件 · 共 {size}（含各服缓存副本）": (
        "{files} files · {size} in total (including per-server cache copies)"
    ),
    "释放 {exclusive} · 共用 {shared}": "frees {exclusive} · shared {shared}",
    "释放 {size}": "frees {size}",
    "不释放 · 共用 {size}": "frees nothing · shared {size}",
    "无占用": "No usage",
    "{server} · 卸载游戏本体": "{server} · uninstall the game itself",
    "{server} · {version}": "{server} · {version}",
    "无对应缓存的切换补丁": "Switch patches without matching cache",
    "待应用的预下载与分包": "Pending predownloads and pack transfers",
    "已应用的更新历史": "Applied update history",
    "共享补丁器缓存": "Shared patch tool cache",
    "{tier} · {name}": "{tier} · {name}",
    "md5 校验缓存文件": "md5 verification cache files",
    "切换暂存目录": "Switch staging directory",
    "未知的清理类别: {category}": "Unknown cleanup category: {category}",
    "{path} 在游戏目录之外，跳过": "Refusing to delete something outside the game directory: {path}",
    "{path} 不归工具管，跳过": "Refusing to delete an unregistered resource: {path}",
    "档位请用 ww resource <tier> --remove 删除": "Delete tiers with ww resource <tier> --remove",
    "{server} 是当前正在使用的服务器，请先 ww checkout 到其它服务器再删除": (
        "{server} is the server currently in use; run ww checkout to another server first"
    ),
    "删除 {path} 失败: {err}": "Failed to delete {path}: {err}",
    "（当前服务器，需先 ww checkout 才能删除）": (" (current server; run ww checkout before deleting)"),
    "{label}: 无可删除内容": "{label}: nothing to delete",
    "{label} · {target}: {detail}": "{label} · {target}: {detail}",
    "服务器差异缓存": "Server diff cache",
    "各服在本地的完整文件，以及涉及它的切换补丁": (
        "Each server's full local files, plus the switch patches that touch them"
    ),
    "预下载和补丁缓存": "Predownload and patch cache",
    "待应用的预下载与分包传输缓存、已应用的更新历史与共享补丁器缓存": (
        "Predownloads and pack transfer caches waiting to be applied, applied update history, and shared patch tool caches"
    ),
    "画质档位": "Quality tiers",
    "画质资源": "Graphics resources",
    "已安装画质资源的内容目录、md5 校验记录与安装登记": (
        "Installed graphics-resource content directories, md5 verification records and install records"
    ),
    "校验md5缓存": "md5 verification cache",
    "文件 md5 记录，删除后下次校验重新计算": "File md5 records; recomputed on the next check after deletion",
    "临时文件": "Temporary files",
    "中断遗留的暂存文件": "Staging files left behind by an interruption",
    # --- base/errors.py ---
    "\n原因：官方资源清单包含当前工具未适配的路径或格式，常见于官方更新了资源目录结构。"
    "\n解决办法：请先升级 ww-manager 后重试；若已是最新版，请携带完整错误信息到 GitHub 提交 issue: {url}": (
        "\nCause: the official resource manifest contains a path or format this tool does not support; "
        "the official resource layout may have changed.\n"
        "Fix: upgrade ww-manager and retry; if already on the latest version, "
        "report the full error at GitHub: {url}"
    ),
    # --- commands/resource_updates.py ---
    "{pack} 的补丁索引格式还不支持，游戏文件未改动。": (
        "{pack} patch index format is not supported yet; no game files were modified."
    ),
    "{pack} 废弃资源未能全部删除，未登记新版本": (
        "{pack} obsolete resources were not all deleted; the new version was not recorded"
    ),
    "当前渠道没有分包更新配置": (
        "This channel provides no pack update config; other tiers or channels will not be used instead"
    ),
    "分包安装记录配置错误": "Invalid pack install record config",
    "分包配置中没有可用 CDN": "The pack config has no usable CDN",
    "没有可用的分包更新：预下载没开放，或者已经是最新版本": (
        "No pack update available: predownload is not open yet or the current version is the latest; "
        "no plan was created"
    ),
    "分包更新尚未应用完成；请先运行 ww incremental --apply，再校验新版本": (
        "The pack update has not been applied yet; run ww incremental --apply before verifying the new version"
    ),
    "当前版本与上次更新记录不符，拒绝使用旧记录修复或回退版本": (
        "The current version does not match the last update record; refusing to repair or roll back from it"
    ),
    "非法补丁路径: {dest}（路径必须是游戏目录内的相对路径，不能包含 ..、盘符或空字节）。": (
        "Invalid patch path: {dest} (the path must be relative to the game directory and cannot contain .., "
        "drive letters, or NUL bytes)."
    ),
    "补丁文件记录不是对象。": "The patch file record is not an object.",
    "补丁文件大小非法: {item}。": "Invalid patch file size: {item}.",
    "补丁文件 MD5 非法: {item}。": "Invalid patch file MD5: {item}.",
    "补丁索引 {key} 必须为数组。": "Patch index {key} must be an array.",
    "补丁组必须为对象。": "A patch group must be an object.",
    "补丁组 {key} 为空或格式尚不支持。": "Patch group {key} is empty or its format is not supported yet.",
    "差分组缺少带大小和 MD5 的传输记录: {dest}。": (
        "The diff group lacks a transfer record with size and MD5: {dest}."
    ),
    "差分组输出路径重复: {dest}。": "Duplicate diff group output path: {dest}.",
    "补丁同时写入并删除同一路径: {dest}。": "The patch both writes and deletes the same path: {dest}.",
    "补丁目标不是普通文件: {dest}；请检查游戏目录中该路径是否被同名目录占用，移走后重试": (
        "The patch target is not a regular file: {dest}; check whether a directory with the same name "
        "occupies that path in the game directory and move it away before retrying"
    ),
    "补丁输出路径重复: {dest}。": "Duplicate patch output path: {dest}.",
    "common 清单越界到档位目录: {dest}。": "The common manifest reaches into a tier directory: {dest}.",
    "common 清单试图覆盖管理记录: {dest}。": ("The common manifest tries to overwrite a management record: {dest}."),
    "{pack} 清单越界: {dest}（该路径不在 {pack} 分包允许访问的目录内）。": (
        "The {pack} manifest is out of bounds: {dest} (the path is outside the directories the {pack} pack may access)."
    ),
    "{pack} 下载缓存缺失或损坏: {dest}；请重跑 ww incremental": (
        "{pack} download cache is missing or damaged: {dest}; rerun ww incremental"
    ),
    "不支持的更新计划格式": "Unsupported update plan format",
    "{name} 配置损坏": "The {name} config is damaged",
    "{name} 版本损坏": "The {name} version is damaged",
    "{name} 索引与下载计划不一致": "The {name} index does not match the download plan",
    "渠道或当前档位已经改变，请恢复下载时的渠道/档位，或重新下载更新计划": (
        "The channel or current tier has changed; restore the channel/tier used for the download "
        "or fetch the update plan again"
    ),
    "分包列表不匹配": "The pack list does not match",
    "缺少资源配置": "Missing resource config",
    "无法读取分包更新计划: {err}": "Cannot read the pack update plan: {err}",
    "分包配置中的 CDN 节点缺少可用字段: {err}": ("A CDN node in the pack config is missing usable fields: {err}"),
    "此预下载配置的格式可能未适配，请到 GitHub 提交 issue: "
    "https://github.com/timetetng/wutheringwaves-cli-manager/issues": (
        "This predownload config format may not be supported; please report it at https://github.com/timetetng/wutheringwaves-cli-manager/issues"
    ),
    "无法确定 {name} 的源版本；请先用 ww resource {tier} 安装/修复所选档位": (
        "Cannot determine the source version of {name}; install or repair the selected tier "
        "with ww resource {tier} first"
    ),
    "当前渠道的 {name} 更新配置尚未开放": "This channel has not opened the {name} update config yet",
    "{name} 线上目标 {target} 低于本地 {current}，拒绝降级": (
        "{name} remote target {target} is lower than local {current}; refusing to downgrade"
    ),
    "{name} 暂无 {current} → {target} 的匹配补丁（未开放或源版本不支持）；"
    "请等待预下载渠道，或明确选择全量修复；不会自动下载 HD": (
        "{name} has no matching patch for {current} → {target} (not open yet or the source version "
        "is unsupported); wait for the predownload channel or explicitly choose a full repair; "
        "HD will not be downloaded automatically"
    ),
    "{name} 上次更新未完成，不能按同版本直接跳过，请先修复": (
        "The last {name} update did not finish, so the same version cannot simply be skipped; repair it first"
    ),
    "拿不到 {name} 的补丁索引，没有开始下载": (
        "Cannot fetch the {name} patch index; the download has not started and no game files were modified"
    ),
    "下载 {packs}": "Downloading {packs}",
    "[bold cyan]应用增量包": "[bold cyan]Applying incremental packages",
    "{name} 增量包检查失败，游戏未更新；重跑 ww incremental 可续传": (
        "The {name} incremental package check failed and the game was not updated; rerun ww incremental to resume"
    ),
    "增量包下载失败，游戏未更新；重跑 ww incremental 可续传": (
        "The incremental package download failed and the game was not updated; rerun ww incremental to resume"
    ),
    "预下载完成；版本正式开放（维护结束）前请勿 apply": (
        "Predownload finished; do not apply and do not start the game before the version is released (maintenance ends)"
    ),
    "预下载完成；维护时间 {time}，维护结束前请勿 apply": (
        "Predownload finished; maintenance time is {time}; do not apply before maintenance ends"
    ),
    "分包增量下载失败: {err}": "Pack incremental download failed: {err}",
    "{name} 源版本已改变，拒绝应用旧计划: {current}": (
        "The {name} source version has changed; refusing to apply the old plan: {current}"
    ),
    "分包资源尚未全部下载成功，请先重跑 ww incremental": (
        "Pack resources are not all downloaded yet; rerun ww incremental first"
    ),
    "应用 {packs}": "Applying {packs}",
    "开始应用 {jobs} 个增量包（{packs} 个分包），并发 {workers} 个；部分大文件可能耗时数分钟，请勿中断进程。": (
        "Applying {jobs} incremental groups ({packs} packages) with concurrency {workers}; "
        "large files can take minutes, do not interrupt the process."
    ),
    "{pack} 应用未完成；主版本未升级，请勿启动游戏，重跑 ww incremental --apply 续作": (
        "{pack} was not fully applied; the main version was not upgraded, do not start the game, "
        "rerun ww incremental --apply to continue"
    ),
    "{name} 迁移失败，请运行 'ww sync' 修复。": "{name} migration failed; run 'ww sync' to repair.",
    "分包增量应用失败: {err}；请勿启动游戏，可重跑命令继续": (
        "Pack incremental apply failed: {err}; do not start the game, rerun the command to continue"
    ),
    "{name} 缓存版本或索引与更新计划不匹配，未开始应用": (
        "The {name} cache version or index does not match the update plan; the apply has not started"
    ),
    "{name} 缓存元数据无法读取（{directory}）: {err}": ("Cannot read the {name} cache metadata ({directory}): {err}"),
    "{name}: 无可更新文件": ("{name}: no files to update"),
    "{name}: 无可校验新文件": ("{name}: no new files to verify"),
    # core.py
    "无效的服务器类型: {server}": "Unsupported server: {server}",
    "正在获取 {server} 服配置...": "Reading {server} channel config...",
    "无法获取启动器配置信息": "Unable to read launcher config",
    "下载文件清单 (Index)...": "Downloading the file index...",
    "无法下载文件清单": "Unable to download the file index",
    "使用 CDN: {node}": "Using CDN: {node}",
    "准备下载 {count} 个文件，总大小: {size}": "Preparing {count} files, total {size}",
    "资源档位配置地址为空": "Resource tier config URL is empty",
    # --- commands/incremental_reminder.py ---
    "鸣潮有可下载的增量包": "Incremental package available for Wuthering Waves",
    "[鸣潮] {version} 可下载增量包！": "[WuWa] {version} incremental package available!",
    "使用 ww predownload 下载": "Download it with ww predownload",
    "{time}（UTC+8）": "{time} (UTC+8)",
    "下一版本": "Next version",
    "预下载": "Predownload",
    "维护时间": "Maintenance time",
    "未开启": "Not open yet",
    "下一版本：{version}": "Next version: {version}",
    "预下载：{time}": "Predownload: {time}",
    "维护时间：{time}": "Maintenance: {time}",
    # --- commands/update_reminder.py ---
    "[ww-manager] {version} 可更新！": "[ww-manager] {version} update available!",
    "使用 ww update 更新": "Update with ww update",
    "正在获取资源档位配置...": "Reading the resource tier config...",
    "无法获取有效的官方画质配置，请检查网络或更新工具后重试": (
        "Could not read a valid tier config. Check the network or update this tool, then retry."
    ),
    "无法读取本地配置: {e}": "Unable to read the local config: {e}",
    "无法读取本地配置: 配置或 bundles 不是 JSON 对象": (
        "Unable to read the local config: config or bundles is not a JSON object"
    ),
    "当前档位非法": "Invalid active tier",
    "分包版本记录非法": "Invalid package version record",
    "分包版本必须为非空字符串": "Package version must be a non-empty string",
    "无法读取档位选择记录: {e}": "Unable to read the tier selection record: {e}",
    "缓存: {count} 个文件，占用逻辑空间 {size}": "Cache: {count} files, {size} logical",
    "（{parts}）": " ({parts})",
    "无效的缓存策略: {mode}": "Invalid cache mode: {mode}",
    "本地配置已更新: {server} ({version})": "Local config updated: {server} ({version})",
    "{tier} 包版本 {version} 与基础版本 {base} 不一致，记为未完成": (
        "{tier} package version {version} does not match base version {base}; marked incomplete"
    ),
    # --- commands/runtime.py ---
    "未找到 run_ww，请先在安装引导中安装 Linux 运行环境": (
        "run_ww not found; install the Linux runtime from the install guide first"
    ),
    "无法执行 run_ww --check: {e}": "Unable to run run_ww --check: {e}",
    "run_ww --check 退出码 {code}": "run_ww --check exited with code {code}",
    "无法启动游戏: {e}": "Unable to launch the game: {e}",
    "未找到 ww-manager 的 scripts/setup-linux.sh；请确认源码仓库存在或设置 WW_SETUP_LINUX_SCRIPT": (
        "scripts/setup-linux.sh was not found; keep a source checkout or set WW_SETUP_LINUX_SCRIPT"
    ),
    "无法启动安装脚本: {e}": "Unable to start the setup script: {e}",
    "安装脚本退出码 {code}": "Setup script exited with code {code}",
}
