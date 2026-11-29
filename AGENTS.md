# AGENTS.md

鸣潮 Linux 桌面端命令行管理器 ww。Python 3.13 + typer，入口 ww_manager.cli:app。

## 常用命令

uv sync 装依赖（uv 项目，不用 pip）
uv run ww status 不带 -p 时从游戏目录推断根路径
uv run ww checkout bilibili 服务器切换
uv run ww download hd、ww resource hd、ww predownload [--apply] 全量下载、单档位安装、增量更新
make lint 与 CI 同一套门禁
make format 自动修复并格式化

## 分层与依赖方向

base ← ui / game / incremental ← commands ← core.py / cli.py

tests/test_layers.py 用 ast 检查 import，越界即失败。config.py 是纯数据表，不 import 内部模块。

## 模块地图

cli.py — typer 命令注册、参数解析、退出码
core.py — WGameManager：状态所有权与对 commands 的一行委托
config.py — 三服入口 URL、CDN、资源路径
base/errors.py — 异常层级与 as_context
base/paths.py — 托管路径常量、清单路径规范化、旧布局迁移表
base/fs.py — 游戏目录受限视图、原子写入、reflink 复制
base/http.py — 控制面请求、UA、重试
base/download.py — 单文件分段下载、批量并行、断点续传、进度
base/verify.py — 文件与分块 md5 校验
base/chunk_repair.py — 按分块 md5 重取坏块
base/disk_usage.py — 缓存目录逻辑大小与 btrfs 独占空间
base/appconfig.py — 用户级设置
base/versions.py — 版本号比较
game/official.py — 启动器 index 归一化、清单生成与校验
game/servers.py — 渠道入口、CDN 节点选择、清单地址
game/launcher.py — 渠道判定
game/tiers.py — 档位顺序、中文名、安装状态码
game/hashes.py — 本地文件摘要缓存
game/manifests.py — 两份资源清单的差异集合
game/logs.py — 客户端日志解密、抽卡链接
incremental/engine.py — 整包差分引擎：下载、校验、应用、迁移
incremental/protocol.py — 增量索引协议
incremental/appliers.py — krpatch 与 hpatchz 的获取和可用性检查
incremental/scheduler.py — 应用线程池与多包下载批
incremental/run.py — 一次 apply 的运行状态与统计
commands/checkout/ — 换服：use_case 编排与官/B 差异缓存，delta 国际服尾部差分
commands/sync.py — 公共资源与画质档位对齐
commands/resource.py — 档位安装、校验、切换、移除
commands/resource_updates.py — 分包增量计划：下载、应用、校验
commands/incremental.py — 新旧引擎分流
commands/interactive.py — 菜单与确认
commands/clean.py — 磁盘资源分类统计与删除
commands/status.py、log.py、update.py — 状态、日志、自更新
ui/ — progress 进度条、menu 单选菜单、report 统计文案

## 调用链

ww checkout：core.WGameManager.checkout → commands/checkout/use_case.checkout
ww download：core.download_full / sync_files → commands/sync.py
ww resource：core.download_resource_tier → commands/resource.py
ww predownload：core.download_incremental / apply_incremental → commands/incremental.py
简化分流：有计划走 commands/resource_updates.py，无计划且档位为 hd 走 incremental/engine.py

## 磁盘布局

游戏根目录下只有 .ww_manager/ 属于本工具；launcherDownloadConfig.json 是游戏原生文件，工具读写但不拥有。

.ww_manager/state.json — 各包版本、active_tier、incomplete 标记
.ww_manager/checkout_cache_mode.json — 国际服缓存策略
.ww_manager/md5_cache.json、md5_cache_resource_<tier>.json — 文件摘要缓存
.ww_manager/tiers/<pack>.json — 档位安装标记
.ww_manager/cache/packs/plan.json — 已应用的更新历史
.ww_manager/download/packs/ — 待应用的计划与分包传输缓存
.ww_manager/diff_cache/ — 跨服差异缓存

## 数据约束

计划文件由 schema 字段标识；_read_plan 校验 server、tier、{common, tier} 与索引 sha256。
应用成功后基础版本取 common 包的目标版本；目标版本低于本地版本时报错。
三服各有独立的 common 与档位清单，cn 与 bilibili 的 common 同名文件也有 md5 不一致的。
docs/ 不参与 ruff。

## 换服缓存

cn↔bilibili 复用 diff_cache 中对方服的完整文件。
涉及 global 时按尾部字节区间差分：.pak 窗口上限 64 MiB，其它文件 8 MiB；无法对齐的文件整文件下载并写入 diff_cache。
cache_mode：full 保存完整目标文件（reflink 恢复），patch 只保存区间补丁，auto 按 reflink 支持选择。

## 找代码

codegraph_explore 一次返回符号原文、调用者数量与相关测试；module_report 看文件结构；
read_symbol 取单个符号正文；lens_diagnostics 查类型错误。

## 文档

README.md（中文）、docs/README.en.md、docs/architecture.md、docs/launcher-index.md、
docs/linux.md、docs/wuwa-launcher.md
