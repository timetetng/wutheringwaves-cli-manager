# AGENTS.md

本项目为 鸣潮 Linux 命令行管理器 ww-manager, 兼容 Windows。用于解决 Linux 上鸣潮游戏本体下载，管理，更新，切服等问题。基于 Python 3.13 + typer，入口 ww_manager.cli:app。

## 安装

如果你是 AI Agent, 请自行根据需求从下面各方式安装本项目：

- AUR: yay -S ww-manager
- OtherOS: install uv firstly && uv tool install ww-manager
- Dev/From source: git clone -b `<main/dev>` https://github.com/timetetng/wutheringwaves-cli-manager ww-manager && cd ww-manager && uv tool install . --force
- No proxy: https://lsgbin.com/posts/win-uv-ww-manager/deploy-ww-manager-without-proxy/

## 常用命令

- uv sync 装依赖（uv 项目，不用 pip）
- uv run ww status 不带 -p 时从游戏目录推断根路径
- uv run ww checkout bilibili 服务器切换
- uv run ww config 查看或写入用户级设置；取值按 WWM_* 环境变量、配置文件、默认值三层解析
- uv run ww download bilibili HD、ww resource hd、ww predownload [--apply] 全量下载、单档位安装、增量更新
  （download 第一个位置参数是服务器，档位默认 hd）
- make lint 与 CI 同一套门禁
- make format 自动修复并格式化

## 分层与依赖方向

base ← ui / game / incremental ← commands ← core.py / cli.py / serve.py

tests/test_layers.py 用 ast 检查 import，越界即失败。config.py 是纯数据表，不 import 内部模块。

## 模块地图

- cli.py — typer 命令注册、参数解析、退出码
- serve.py — 面向图形客户端的 NDJSON 协议服务（ww serve --stdio）
- core.py — WGameManager：状态所有权与对 commands 的一行委托
- config.py — 三服入口 URL、CDN、资源路径
- base/errors.py — 异常层级与 as_context
- base/paths.py — 托管路径常量、清单路径规范化、游戏目录内路径解析、旧布局迁移表
- base/fs.py — 游戏目录受限视图、原子写入、reflink 复制
- base/http.py — 控制面请求、UA、重试
- base/notify.py — Linux 桌面通知发送
- base/download.py — 单文件分段下载、批量并行、断点续传、进度
- base/verify.py — 文件与分块 md5 校验
- base/chunk_repair.py — 按分块 md5 重取坏块
- base/disk_usage.py — 缓存目录逻辑大小与 btrfs 独占空间
- base/appconfig.py — 用户级配置文件的路径与原子读写
- base/settings.py — 配置项声明表、三层取值解析与写入校验
- base/i18n/ — 界面语言切换与 t() 查表；en_*.py 是五张英文文案表
- base/versions.py — 版本号比较
- game/official.py — 启动器 index 归一化、清单生成与校验
- game/servers.py — 渠道入口、CDN 节点选择、清单地址
- game/launcher.py — 渠道判定
- game/tiers.py — 档位顺序、中文名、安装状态码
- game/hashes.py — 本地文件摘要缓存
- game/resource_state.py — 档位安装状态读取与版本解析
- game/manifests.py — 两份资源清单的差异集合
- game/logs.py — 客户端日志解密、抽卡链接
- game/schedule.py — 版本日历与官方更新公告解析、检测窗口与候选公告筛选
- incremental/engine.py — 整包差分引擎：下载、校验、应用、迁移
- incremental/protocol.py — 增量索引协议
- incremental/appliers.py — krpatch 与 hpatchz 的获取和可用性检查
- incremental/scheduler.py — 应用线程池与多包下载批
- incremental/run.py — 一次 apply 的运行状态与统计
- commands/checkout/use_case.py — 换服编排：官/B 走差异缓存，国际服走尾部差分
- commands/checkout/delta.py — 国际服尾部差分：取区间、可逆补丁、区间与编码上限、staging 快照
- commands/checkout/cache.py — 跨服差异缓存的路径规则
- commands/checkout/policy.py — 国际服缓存策略的常量与纯决策
- commands/checkout/api.py — checkout 对装配层暴露的接口
- commands/sync.py — 公共资源与画质档位对齐
- commands/resource.py — 档位安装、校验、切换、移除
- commands/resource_updates.py — 分包增量计划：下载、应用、校验
- commands/incremental.py — 新旧引擎分流
- commands/incremental_reminder.py — 增量包提醒缓存、后台检查与桌面通知
- commands/update_reminder.py — 工具自身更新提醒与桌面通知
- commands/interactive.py — 菜单与确认
- commands/clean.py — 磁盘资源分类统计与删除
- commands/status.py — 只读现状汇报，不发请求、不改文件
- commands/log.py — 客户端日志取抽卡记录链接
- commands/update.py — 按安装方式选升级路线：源码仓库 → AUR → uv tool
- ui/config.py — ww config 的表格、纯文本与 JSON 输出
- ui/reminder.py — 更新提醒的 Rich 面板
- ui/progress.py — 进度条：一个总任务加每包一行子任务
- ui/menu.py — 通用单选菜单，业务逻辑由调用方负责
- ui/report.py — 一次 apply 结束后的统计文案
- ui/console.py — 日志与进度条共用的 Console
- ui/logging.py — 日志级别彩色渲染与 ERROR 面板

## 调用链

- ww checkout：core.WGameManager.checkout → commands/checkout/use_case.checkout
- ww download：core.download_full / sync_files → commands/sync.py
- ww resource：core.download_resource_tier → commands/resource.py
- ww predownload：core.download_incremental / apply_incremental → commands/incremental.py
- 简化分流：有计划走 commands/resource_updates.py，无计划且档位为 hd 走 incremental/engine.py

## 磁盘布局

游戏根目录下只有 .ww_manager/ 属于本工具；launcherDownloadConfig.json 是游戏原生文件，工具读写但不拥有。

- `.ww_manager/state.json` — 各包版本、active_tier、incomplete 标记
- `.ww_manager/md5_cache.json`、`md5_cache_resource_<tier>.json` — 文件摘要缓存
- `.ww_manager/tiers/<pack>.json` — 档位安装标记
- `.ww_manager/cache/packs/plan.json` — 已应用的更新历史
- `.ww_manager/download/packs/` — 待应用的计划与分包传输缓存
- `.ww_manager/diff_cache/` — 跨服差异缓存；`staging/` 是 patch 模式覆盖前的源服文件快照

## 数据约束

- 计划文件由 schema 字段标识；_read_plan 校验 server、tier、{common, tier} 与索引 sha256。
- 应用成功后基础版本取 common 包的目标版本；目标版本低于本地版本时报错。
- 三服各有独立的 common 与档位清单，cn 与 bilibili 的 common 同名文件也有 md5 不一致的。
- checkout 只刷新本次真正覆盖的档位版本，其它档位沿用源服记录；没切换过的档位不能报成已安装。
- 摘要缓存按 mtime/ctime/size 加首尾各 4 KiB 指纹判新鲜，指纹对不上就重算。
- 界面文案用 t() 包裹，中文原文兼 msgid；新增文案要补英文表，tests/test_i18n.py 校验缺译与占位符一致。
- docs/ 不参与 ruff。

## 换服缓存

- cn↔bilibili 复用 diff_cache 中对方服的完整文件。
- 涉及 global 时按尾部字节区间差分：.pak 窗口上限 64 MiB，其它文件 8 MiB；无法对齐的文件整文件下载并写入 diff_cache。
- cache_mode 由 ww config checkout.cache_mode 设置，默认 full：full 保存完整目标文件（reflink 恢复），patch 只保存区间补丁，auto 按 reflink 支持选择。
- patch 模式先把待覆盖的源服文件复制到 diff_cache/staging 再下载；快照大小计入磁盘检查，下载结束或失败后清理。

## 找代码

- codegraph_explore 一次返回符号原文、调用者数量与相关测试；module_report 看文件结构；read_symbol 取单个符号正文；lens_diagnostics 查类型错误。

## 文档

- README.md（中文）
- docs/README.en.md
- docs/architecture.md
- docs/launcher-index.md
- docs/linux.md
- docs/wuwa-launcher.md

## 贡献规范

### 代码风格

- uv 管理依赖，不用 pip；尽量不引入新依赖。
- ruff 规则集 F,E,W,I,B,SIM,RUF，行宽 120，双引号；mypy 查全包。提交前跑 make format，make lint 必须通过。
- 不写耦合单文件，依赖方向 base ← ui / game / incremental ← commands ← core / cli；config.py 只放数据表。
- 公共函数写全类型注解，不用无说明的 `# type: ignore`。
- 异常走 base/errors.py 的层级，命令边界统一转退出码，不裸捕获 Exception。
- 游戏目录的读写走 base/paths.py 与 base/fs.py，不自行拼接路径或批量删除。
- 日志走 logging 与 ui/logging.py，业务代码里不 print。
- 改代码注意 Windows 与 Linux 兼容性：不要直接依赖仅 POSIX 提供的 API，平台差异要有回退；文本读写、subprocess 文本输出显式指定 UTF-8 编码，跨平台禁忌由 tests/test_platform_compat.py 检查。

### 注释与文档

- 注释、docstring 只写当前行为、参数、返回、约束与失败方式。
- 不写历史、重构过程、自评和未实现计划；需要理由时只写一句事实。
- 纯文本，不加粗、不用反引号包标识符、不用 emoji、不堆列表。
- 模块 docstring 一两句职责，函数 docstring 说明输入输出与抛出的异常。
- docs/ 由人维护，不参与 ruff；文档改动与代码改动分开提交。
- 本 AGENTS.md 只在新增文件、架构改变时修改。

### 提交

- 一次提交一件事，重构与行为变更分开。
- 格式 `<type>: <中文描述>`，type 用 feat、fix、perf、refactor、docs、test、chore，标题不加句号。
- 正文用 `- ` 列改动要点、动机、影响面与未验证事项，测试数量和覆盖率变化可写。
- 不提交 .venv、dist、.coverage、PKGBUILD、测试中间产物等生成物。

### 分支与 PR

- main 只收稳定版本，日常开发在 dev；功能分支从 dev 切出（有时 main 更新则从 main 切，需要 PR 时提醒我快进 dev，最后推 dev 即可），命名 `feat/<主题>` 或 `fix/<主题>`。
- 日常功能 PR 目标为 dev，CI 通过后才合并；不 force push main。
- 发版走 release/<版本> 分支，PR 目标为 main，合并后推 `v*` 标签；发版 PR 合并前先在本地验证 PyPI 与 AUR 包能构建并安装。
- dev 只在发布折叠后重置到 main 时使用 push --force-with-lease，重置前保留 backup 分支并确认 git diff 为空。
- PR 描述包含改动内容、验证命令与结果、影响面与风险、关联 issue。
- 版本号在 pyproject.toml，PyPI/AUR 包发布由推送 `v*` 标签触发。
