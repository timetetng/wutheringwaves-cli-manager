# 架构

ww 是命令行工具：读取官方启动器 index，下载与校验游戏资源、画质档位，在三服之间切换，
下载并应用增量补丁。Python 3.13 + typer，入口 ww_manager.cli:app。

依赖方向：

    base ← ui / game / incremental ← commands ← core.py / cli.py / serve.py

模块职责与调用链见 AGENTS.md。

## 分层

base
    外设：路径、文件、下载、校验、HTTP、异常、用户级设置与界面文案。不认识档位与补丁包。

game
    游戏规则：启动器 index 归一化、渠道判定、档位语义、清单比较、本地 md5 校验缓存。
    不做网络 IO。

incremental
    增量补丁子系统：索引协议、补丁器获取、整包差分引擎、调度、运行状态。

ui
    终端表现：进度条、单选菜单、统计文案、配置表格。不做业务判断。

commands
    用例层，一个模块对应用户的一个动作。首参是依赖协议，不 import core。

core.py / cli.py / serve.py
    装配点：构造 WGameManager、注册 typer 命令、把结果转成输出与退出码；
    serve.py 提供 ww serve --stdio 的 NDJSON 协议服务。

config.py
    游戏侧数据表（服务器入口、CDN、资源路径），不 import 任何内部模块。

## 源码结构

包路径是 src/ww_manager，目录与上面五层一一对应；每个文件的职责见 AGENTS.md 的模块地图。
commands 下只有 checkout 是子包，其余用例各占一个模块。

    src/ww_manager/
        cli.py
        core.py
        serve.py
        config.py
        base/
            appconfig.py
            chunk_repair.py
            disk_usage.py
            download.py
            errors.py
            fs.py
            http.py
            notify.py
            i18n/
                __init__.py
                en_checkout.py
                en_cli.py
                en_commands.py
                en_engine.py
                en_ui.py
            paths.py
            settings.py
            verify.py
            versions.py
        game/
            hashes.py
            launcher.py
            logs.py
            manifests.py
            official.py
            resource_state.py
            servers.py
            tiers.py
        incremental/
            appliers.py
            engine.py
            protocol.py
            run.py
            scheduler.py
        ui/
            config.py
            console.py
            logging.py
            menu.py
            progress.py
            reminder.py
            report.py
        commands/
            checkout/
                api.py
                cache.py
                delta.py
                policy.py
                use_case.py
            clean.py
            incremental.py
            incremental_reminder.py
            interactive.py
            log.py
            resource.py
            resource_updates.py
            status.py
            sync.py
            update.py
            update_reminder.py

## 依赖规则

由 tests/test_layers.py 用 ast 静态检查，违反即测试失败。

1. base 只依赖标准库与第三方库。
2. game 只依赖 base 与 config。
3. ui 只依赖 base 与第三方库。
4. incremental 只依赖 base。
5. commands 可依赖 base、game、ui、incremental、config 与 commands 内部模块。
6. core 与 cli 可用任何层；除它们之外任何模块不得 import core 或 cli。
7. if TYPE_CHECKING 块内的导入只用于类型标注，不计入运行时依赖。

## 用例的依赖协议

每个用例首参是实现所需接口的 Protocol：

    CheckoutDeps   commands/checkout/use_case.py
    SyncDeps       commands/sync.py
    ResourceDeps   commands/resource.py
    UpdaterDeps    commands/resource_updates.py

WGameManager 为每个用例保留同名的一行委托，因此方法级测试注入与直接调用管理器都有效。

## 增量更新的数据流

    plan_download       写预下载清单与索引，产出作业清单
    DownloadBatch       多个分包共用一条进度条与一个线程池
    prepare_apply       选补丁器，按输出总量降序返回分组
    run_apply_jobs      应用分组，结果按分包名归档
    migrate_outputs     迁移输出、删除废弃文件、登记版本、清理下载目录

## 托管文件布局

游戏根目录下只有两项属于本工具：游戏原生的 launcherDownloadConfig.json（工具读写但不拥有），
以及工具目录：

    <game>/.ww_manager/
        state.json                              档位、分包版本、incomplete 标记
        md5_cache.json                          全量 md5 校验缓存
        md5_cache_resource_{sd,hd,uhd}.json     按档位的 md5 校验缓存
        tiers/{common,sd,hd,uhd}.json            档位安装标记
        cache/packs/plan.json                   已应用的更新历史
        download/packs/                         待应用的预下载与分包传输缓存
        diff_cache/                             跨服差异缓存
            staging/                            patch 模式覆盖前的源服文件快照

旧布局（散在游戏根目录的 wwm_* 文件与目录）由 Workspace.migrate() 在管理器初始化时迁移一次：

- 只搬 paths.py 中登记过的旧路径；
- 目标已存在时保留目标，不覆盖；
- 旧路径是软链接时跳过；
- 单个文件失败只记警告；
- 旧目录搬空后才删除。

## 质量门禁

make lint 等价于 CI：

    ruff check .               F,E,W,I,B,SIM,RUF（忽略 RUF001/2/3 中文标点）
    ruff format --check .
    mypy                       全包，py.typed，check_untyped_defs
    unittest discover -s tests
    coverage                    branch，只报告不设阈值

tests/test_layers.py 守卫上面七条依赖规则，并用 GuardItselfTest 验证守卫本身能抓住
绝对导入、相对导入、TYPE_CHECKING 三种写法。
