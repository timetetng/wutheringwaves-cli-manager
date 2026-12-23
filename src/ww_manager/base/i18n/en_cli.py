"""英文文案表：cli 命令帮助与入口提示（ww_manager/cli.py）。"""

MESSAGES: dict[str, str] = {
    # --- 入口与路径 ---
    "鸣潮命令行管理器 v{version}": "WutheringWaves CLI Manager v{version}",
    " [bold yellow](最新版本 {version} 可用！)[/bold yellow]": (
        " [bold yellow](version {version} is available!)[/bold yellow]"
    ),
    "错误: 未设置游戏路径。请使用 --path 指定。": "Error: game path is not set. Use --path to specify it.",
    "错误: 路径不存在 {path}": "Error: path does not exist: {path}",
    "默认路径未保存: {err}": "Default path not saved: {err}",
    "默认路径已更新为: {path}": "Default path updated to: {path}",
    "[ww] 已自动安装 {shell} 补全脚本, 重启终端生效": (
        "[ww] Installed the {shell} completion script; restart the terminal to activate it"
    ),
    "游戏安装目录": "Game installation directory",
    "显示详细调试日志": "Show verbose debug logs",
    "显示工具版本号": "Show the tool version",
    # --- config ---
    "查看和修改用户级设置\n\n"
    "不带参数列出全部配置项、生效取值与来源；只给键名时显示单项；\n"
    "给出取值即写入配置文件，--unset 删除该项。\n"
    "取值按环境变量、配置文件、默认值的顺序确定，环境变量以 WWM_ 开头。\n"
    "输出为表格；标准输出不是终端时退为制表符分隔的纯文本，--json 输出结构化数据。\n"
    "示例：ww config lang en、ww config download.workers 12、ww config --unset lang。": (
        "Show and change user-level settings\n\n"
        "Without arguments, list every option with its effective value and source; with only a key, show that entry;\n"
        "with a value, write it to the config file, and --unset removes the entry.\n"
        "Values resolve from environment variables, then the config file, then defaults;\n"
        "environment variables start with WWM_.\n"
        "Output is a table; when stdout is not a terminal it falls back to tab-separated text, and --json emits JSON.\n"
        "Examples: ww config lang en, ww config download.workers 12, ww config --unset lang."
    ),
    "配置项名；省略时列出全部": "Configuration key; omit to list all",
    "要写入的取值；省略时只显示取值": "Value to write; omit to show the current value",
    "删除该项，回到默认值或环境变量": "Remove this entry, falling back to the default or environment variable",
    "用 JSON 输出列表或单项，便于脚本解析": "Output as JSON, for scripts",
    "写入或删除时要带上配置项名": "A configuration key is required when writing or removing",
    "已删除 {key}，当前取值 {value}": "Removed {key}; current value is {value}",
    "{key} = {value}": "{key} = {value}",
    "环境变量 {env} 会覆盖该值": "The environment variable {env} overrides this value",
    "操作失败: {err}": "Operation failed: {err}",
    # --- update ---
    "更新工具": "Update the tool",
    "开始检测更新环境...": "Checking the update environment...",
    "检测到源码仓库: {repo}": "Source repository detected: {repo}",
    "正在拉取最新代码并重新安装...": "Pulling the latest code and reinstalling...",
    "源码更新成功！": "Source update succeeded.",
    "源码更新失败，详见日志": "Source update failed; see the log",
    "检测到通过 AUR 安装，尝试刷新索引并更新...": "Installed from AUR; refreshing indexes and updating...",
    "未找到 yay，请手动执行 {cmd} 更新。": "yay not found; run {cmd} manually to update.",
    "AUR 更新指令执行完成。": "AUR update command finished.",
    "yay 更新失败，详见日志": "yay update failed; see the log",
    "正在通过 uv 检查更新...": "Checking for updates through uv...",
    "无法识别安装环境，请手动执行更新。": "Install method not recognized; update manually.",
    "uv 更新指令已执行。": "uv update command executed.",
    "uv 更新失败。\n请手动执行 {cmd}": "uv update failed.\nRun {cmd} manually",
    # --- status / sync ---
    "查看状态": "Show status",
    "读取状态失败: {err}": "Failed to read status: {err}",
    "校验并修复文件\n\n"
    "按当前默认档位校验公共资源与画质包，修复缺失或损坏的文件。\n"
    "清单与文件大小自上次校验后未变化时跳过哈希复核，--recheck 强制全量。": (
        "Verify and repair files\n\n"
        "Checks common resources and the quality pack of the current default tier,\n"
        "repairing missing or corrupt files.\n"
        "Skips re-hashing when manifests and file sizes are unchanged since the last check;\n"
        "--recheck forces a full pass."
    ),
    "仅绕过下载空间检查": "Skip only the download space check",
    "仅绕过下载空间检查，不跳过文件校验": "Skip only the download space check, not file verification",
    "校验并修复新版本文件状态（用于增量更新应用后）": (
        "Verify and repair new-version file state (after applying an incremental update)"
    ),
    "忽略清单指纹，重新哈希校验全部文件": "Ignore manifest fingerprints and re-hash every file",
    "校验发现问题，请根据提示处理": "Verification found problems; follow the hints above",
    "执行失败: {err}": "Execution failed: {err}",
    # --- download / resource ---
    "下载客户端\n\n"
    "不带参数时，依次选择服务器与画质档位；也可直接指定，如 ww download bilibili HD。\n"
    "成功后记住默认档位。": (
        "Download the client\n\n"
        "Without arguments, pick a server and a quality tier interactively; or specify them directly, "
        "e.g. ww download bilibili HD.\n"
        "The chosen tier is remembered on success."
    ),
    "目标服务器；省略进入服务器与档位菜单": "Target server; omit to open the server and tier menu",
    "画质档位: hd / sd / uhd，默认 HD": "Quality tier: hd / sd / uhd, default hd",
    "仅绕过磁盘空间不足检查，不跳过文件校验": "Skip only the disk space check, not file verification",
    "非交互环境请指定服务器和档位，例如 ww download bilibili HD": (
        "Non-interactive shell; specify a server and tier, e.g. ww download bilibili HD"
    ),
    "下载客户端 · 1/2 选择服务器": "Download · 1/2 Pick a server",
    "下载客户端 · 2/2 选择资源档位 · {server}": "Download · 2/2 Pick a resource tier · {server}",
    "下载失败: {err}": "Download failed: {err}",
    "下载画质资源包\n\n"
    "不带档位时进入菜单；非交互终端只显示本地安装记录。\n"
    "已安装且版本匹配的档位无需校验；按 d 删除高亮档位。\n"
    "启动游戏时用 -krqlv=<tier>。\n"
    "--remove 可删掉档位目录、Client/Saved/Resources 下该档位的可选包，以及各服缓存里的同档位副本。": (
        "Download quality resource packs\n\n"
        "Without a tier it opens the menu; a non-interactive terminal only lists local install records.\n"
        "An installed, version-matched tier needs no verification; press d to delete the highlighted tier.\n"
        "Launch the game with -krqlv=<tier>.\n"
        "--remove deletes the tier directory, that tier's optional packages under Client/Saved/Resources, "
        "and the same tier inside each server's cache."
    ),
    "资源档位: sd 流畅 / hd 高清 / uhd 极致；省略打开选择菜单": (
        "Resource tier: sd smooth / hd high / uhd ultra; omit to open the selection menu"
    ),
    "覆盖自动获取的官方画质配置地址": ("Override the auto-fetched official quality config URL (rarely needed)"),
    "忽略 MD5 缓存，重新计算所有文件哈希": "Ignore the MD5 cache and re-hash all files",
    "确认后删除该档位的本体、版本化可选包、各服缓存副本和安装登记": (
        "After confirmation, delete this tier's body files, versioned optional packages, per-server cache copies "
        "and install record"
    ),
    "使用操作选项时须指定档位，例如 ww resource hd --force-md5": (
        "Specify a tier when using action options, e.g. ww resource hd --force-md5"
    ),
    # --- checkout ---
    "切换服务器\n\n"
    "不带参数时选择目标服务器；也可直接指定，如 ww checkout bilibili。\n"
    "官服与 B 服优先复用差异缓存；国际服的缓存策略取自 ww config checkout.cache_mode，\n"
    "--cache-mode 只覆盖本次。": (
        "Switch server\n\n"
        "Without arguments, pick the target server interactively; or specify it, e.g. ww checkout bilibili.\n"
        "CN and Bilibili reuse the diff cache; the global-server cache mode comes from ww config checkout.cache_mode,\n"
        "and --cache-mode overrides this run only."
    ),
    "目标服务器；省略进入选择菜单": "Target server; omit to open the selection menu",
    "切换后强制同步": "Force a sync after switching",
    "国际服缓存策略：{modes}；省略时用 ww config 的值，指定时只对本次生效": (
        "Global-server cache mode: {modes}; omit to use the ww config value, specify to override this run only"
    ),
    "非交互环境请指定服务器，例如 ww checkout bilibili": (
        "Non-interactive shell; specify a server, e.g. ww checkout bilibili"
    ),
    "切换服务器": "Switch server",
    "仅支持 {modes}": "Supported values: {modes}",
    "已取消": "Cancelled",
    "切换失败: {err}": "Switch failed: {err}",
    # --- predownload / incremental ---
    "下载或应用增量更新\n\n"
    "直接运行下载增量包，维护后用 ww predownload --apply 应用更新。\n"
    "新版本开启后也可下载可用的增量更新。incremental 为兼容别名。": (
        "Download or apply incremental updates\n\n"
        "Run it to download incremental packages, then apply them after maintenance with ww predownload --apply.\n"
        "Once a new version opens you can also download the available incremental update. incremental is an alias."
    ),
    "增量更新（predownload 的别名）\n\n用法与 ww predownload 一致：下载增量包，应用时使用 'apply'。": (
        "Incremental update (alias of predownload)\n\n"
        "Same usage as ww predownload: download packages, and use 'apply' to install them."
    ),
    "输入 'apply' 以应用已下载的增量包": "Enter 'apply' to install downloaded incremental packages",
    "应用已下载的增量包": "Apply downloaded incremental packages",
    "覆盖自动获取的分包配置地址": "Override the auto-fetched package config URL (rarely needed)",
    "未知的参数: {action}。直接运行进行下载，应用更新请使用 'apply'。": (
        "Unknown argument: {action}. Run without arguments to download; use 'apply' to install updates."
    ),
    "确定要应用增量更新吗？\n这将会修改现有的游戏文件，请确保游戏目前已维护或更新完毕。": (
        "Apply the incremental update?\nThis modifies existing game files; make sure the game has finished "
        "maintenance or updating."
    ),
    "增量更新应用成功！": "Incremental update applied.",
    "增量更新应用失败": "Failed to apply the incremental update",
    "增量更新资源下载完成！之后可使用 ww predownload --apply 应用更新。": (
        "Incremental packages downloaded. Run 'ww predownload --apply' to install them."
    ),
    "增量更新资源下载失败": "Failed to download incremental packages",
    "增量更新操作失败: {err}": "Incremental update failed: {err}",
    # --- clean / log ---
    "清理磁盘资源\n\n"
    "不带参数进入菜单。\n"
    "正在用的服务器不能删：先 ww checkout 到其他服后才可删除。\n"
    "本机只有一个服时，选它等于卸载游戏本体：删掉游戏目录里除 .ww_manager 以外的全部内容，要键入服务器名确认。": (
        "Clean up disk resources\n\n"
        "Without arguments it opens the menu.\n"
        "The server in use cannot be deleted; run ww checkout to another server first.\n"
        "When it is the only server here, selecting it means uninstalling the game body: everything under the "
        "game directory except .ww_manager is deleted, confirmed by typing the server name."
    ),
    "--yes 直接删，卸载游戏本体仍要键入服务器名": (
        "Skip the confirmation for selected items; uninstalling the game body still requires typing the server name"
    ),
    "清理失败: {err}": "Cleanup failed: {err}",
    "维护尚未开始，预计 {time} 开始；请确认后再应用。": (
        "Maintenance has not started yet; expected to start at {time}. Confirm before applying."
    ),
    "预下载尚未开启，预计 {time} 开放。": "Predownload is not open yet; expected to open at {time}.",
    "获取抽卡记录链接\n\n先在游戏中打开抽卡记录，再运行本命令。": (
        "Get the gacha record link\n\nOpen the gacha records in game first, then run this command."
    ),
    "使用默认浏览器打开链接": "Open the link in the default browser",
    "未找到日志文件": "Log file not found",
    "未找到链接，请先在游戏中打开抽卡记录以更新日志文件。": (
        "No link found; open the gacha records in game first to update the log file."
    ),
    # --- serve ---
    "以 NDJSON 协议在标准输入输出上提供常驻服务\n\n"
    "读取一行一个 JSON 请求，向标准输出写响应与日志、进度事件。\n"
    "写操作串行执行，只读请求并行执行；适合图形客户端作为后端子进程启动。": (
        "Serve NDJSON requests on stdin/stdout\n\n"
        "Reads one JSON request per line and writes responses, log events and progress events to stdout.\n"
        "Write operations run one at a time while read-only requests run in parallel; intended for a GUI "
        "client to spawn as a backend subprocess."
    ),
    "通过标准输入输出收发 NDJSON 消息": "Exchange NDJSON messages over stdin/stdout",
    "仅支持标准输入输出模式": "Only stdin/stdout mode is supported",
}
