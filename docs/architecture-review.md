# 架构评审与重构计划

> 本文记录第一阶段（3a–3e）的拆分计划。**当前状态请先看
> [`architecture-review-2-fixes.md`](architecture-review-2-fixes.md)**——它是第二轮评审的
> 验证与修复台账；本文下半部分的「目标结构 / 映射表」是当时的计划，实际落地名称以台账为准。

基线：`2.4.2`（2026-11-19）。评审方式：全文阅读 + codegraph 调用图/测试可达性 + `ruff check` + 全量回归。

代码量：`src` 6689 行 / `tests` 4509 行 / Rust 2113 行；270 个用例，约 40 秒，全部离线。

## 结论

**分层方向是对的，"编排层"是唯一的结构性债。**

下载引擎（`download.py`）、校验（`verify.py`）、补丁器（`krpatch`）三者边界清晰且各自有测试；
问题集中在把它们粘起来的那一层：它用**继承 + 隐式方法协议 + 模块级全局状态**实现了一个跨实例的
分包状态机，而这个状态机既没有接口声明，也没有显式状态。

因此：**不重写，把隐式协议显式化。** 现有测试覆盖了几乎所有编排路径（codegraph 的
caller-based reachability 显示 `plan_download`、`prepare_apply`、`run_apply_jobs`、
`migrate_outputs`、`_apply_single_group` 全部可达），重构的安全网是够的。

目标结构不以技术分层为准，而是回答三个问题：**规则在哪（`game/`）、有哪些用例（`commands/`）、
看哪里（依赖只能向下）**。具体见下方「目标结构」。

## 数据流（重构前）

```
cli.py ──► WGameManager (core.py, 1229行) ──┬─► download.py   下载引擎
                 │                          ├─► verify.py     哈希/校验（唯一真源）
                 │                          └─► ResourceUpdater (resource_updates.py)
                 │                                    │
                 │                                    ▼
                 └──── 循环依赖（函数内 import 绕开）──► PackIncrementalManager
                                                         └── 继承 ► IncrementalManager
                                                                     (incremental.py, 1879行)
```

增量更新的真实调用链五个阶段，但协议没有声明：

```
plan_download()   → 写 .incremental_download/{indexFile,version_info}.json，产出作业清单
      ↓ DownloadBatch(engines, plans).run()
prepare_apply()   → 选补丁器（krpatch / hpatchz），按输出总量降序返回 group 列表
      ↓ 跨引擎合并 jobs，全局排序
run_apply_jobs()  → 4 线程应用；结果按 id(engine) 归档
      ↓
migrate_outputs() → 逐包迁移、删废弃文件、登记版本、rmtree 下载目录
```

## 状态归属（重构前）
| 持久文件 | 写入者 | 备注 |
|---|---|---|
| `launcherDownloadConfig.json`（游戏原生） | `core.py:1344`、`resource_updates.py:527` | 被 4 个模块读 |
| `wwm_resource_state.json` | `core.py` 6 处 | 档位 + 分包版本 + incomplete 标记 |
| `wwm_md5_cache*.json` | `core.py` 5 处构造 `MD5Cache` | 路径字符串内联 |
| `.incremental_download/packs/plan.json` | `resource_updates.py:407/420/529` | `ready` 字段是唯一状态位 |
| `.ww_manager_cache/packs/plan.json` | `resource_updates.py:528` | 应用历史，供 `ww sync --new` |

5 份状态、3 个模块写入，`_write_local_json` 接受任意相对路径。

## 问题清单

### P0-1 编排协议隐性化：跨实例调用 + 按 `id()` 取结果

> 第二轮评审时发现「按 `id()` 取结果」并未真正落地；现改为按分包名归档
> （`IncrementalManager.result_key`），见台账 P0-2。

`resource_updates.py:484-504`：

```python
jobs = [(engine, group) for _name, engine, groups in prepared for group in groups]
jobs.sort(key=lambda job: job[0]._get_group_size(job[1]), reverse=True)
results = prepared[0][1].run_apply_jobs(jobs, progress, tracker, overall)  # 第 0 个引擎驱动全部
for name, engine, _groups in prepared:
    stats.add(name, results.get(id(engine), {}))  # 按对象身份取回
```

三个问题叠加：`run_apply_jobs` 不读 `self`（自由函数伪装成方法）；用第一个引擎当调度器；
结果字典以 `id(engine)` 为键（对象身份作 key，不可读、不可序列化）。

**修复**：显式 `PackJob` 协议 + `run_apply_jobs` 改为自由函数 + 结果按包名归档。

### P0-2 "缓存未就绪"有 4 种表达方式

| 位置 | 表达 |
|---|---|
| `incremental.py:830 plan_download` | `return None` |
| `incremental.py:1235 prepare_apply` | `return None` |
| `resource_updates.py:164 check_downloaded_files` | `raise ConfigError` |
| `resource_updates.py:424` | `except (OSError, IncrementalError) → raise WWError` |

调用方到处写 `if x is None: return False`，失败原因只留在日志里。且
`check_downloaded_files` 与 `prepare_apply` 职责重叠（都在判断缓存可用性）。

**修复**：统一抛 `IncrementalError` 子类，调用方只处理异常。

### P1-1 异常层级未收敛

- `core.py:83 NetworkError(WWError)` vs `download.py:129 NetworkError(Exception)`：同名不同基类。
- `resource_updates.py:424` 把 `IncrementalError` 降级成 `WWError`，丢掉类型。
- CLI 只捕 `WWError/OSError`；`incremental._download_file`（`incremental.py:1030`）直接把
  `download_single_file` 的异常往上抛，`download.py:522/528` 的分段校验失败会绕开所有处理，
  变成 traceback。

**修复**：`errors.py` 单一根（已实施，见阶段 1）。

### P1-2 全局可变状态：下载取消与连接预算

`download.py:64-79`：`_connection_slots`、`_cancel_event`、`_active_downloads` 三个模块级变量；
`SEGMENTS / MAX_CONNECTIONS / SEGMENT_THRESHOLD` 在 import 时读环境变量（`download.py:58-60`）。

后果：无法按包独立取消（common 与 HD 同时下载时无法只中止一个）；`_enter_download` 靠
"活跃下载数归零时清空标志"的副作用保证正确性；测试只能 patch 模块属性。

**修复**：`DownloadSession` 持有取消事件与连接预算，`DownloadBatch` 向下传递。

### P1-3 UI 端口以位置参数传入

> **仍未落地**（第三轮评审核实）：全仓无 `ApplyPorts`/`GroupReporter`，`_apply_single_group`
> 仍收 6 个位置参数，`scheduler.py` 仍丢弃成功日志。见 `architecture-review-2.md` §4。

`incremental.py:1428`：

```python
def _apply_single_group(self, group, download_dir,
                        log_info, log_warning, log_error,
                        status_callback=None) -> tuple:
```

6 个位置参数，其中 4 个是 IO 端口，调用点在 `incremental.py:1312-1339` 现拼闭包。
`verify.check_files` 的 `progress` 参数同理（内部直接 `progress.advance()` 并改 description）。

**修复**：`GroupReporter` 收口这 4 个回调——**尚未实施**，见上一行的批注。

### P1-4 状态归属分散 + 路径字符串内联

约 15 处硬编码文件名散在 4 个模块；`_managed_path()` 与裸 `self.game_folder /` 两种风格并存
（`core.py:551` vs `core.py:1108`、`incremental.py:657`）。

**已修复**：见下文「托管文件布局」。

未解决：同机两个终端同时跑 `ww sync` 时没有互斥，后写者赢。留待 `Workspace.lock()`。

### P2-1 死代码与双轨入口

- `core.apply_incremental_update`（`core.py:1350`）**全仓无调用者**，但通过
  `core.py:44 from ww_manager.incremental import check_patch_applier` 保持着一条废弃依赖。
- `IncrementalManager.download_incremental`（1011）/ `apply_incremental`（1226）/
  `apply_into`（1404）只剩测试调用。

**处理**：删除 `core.apply_incremental_update`（已实施）；其余三个入口保留，并在 docstring 标注
"仅测试与历史入口使用"。

### P2-2 循环依赖靠函数内 import 遮盖

`core.py:1378/1384/1413` 三处函数内 `from .resource_updates import ...`，而
`resource_updates.py:10` 模块级 `from .core import ...`。根因是 `WGameManager` 同时扮演
"游戏目录管理器"（被下游依赖）与"命令门面"（依赖下游）。

**修复**：拆 `repository.GameRepository` + `commands/`，让依赖单向
`commands → {repository, download, incremental, resource_updates}`。留待阶段 6。

### P3 工程门禁

| 项 | 现状 | 计划 |
|---|---|---|
| Python 版本 | 已对齐：`requires-python >=3.13`，CI 跑 3.13，ruff `target-version = py313` | 已完成（用户决定不维护兼容矩阵：uv 自会拉对应解释器） |
| 类型检查 | 标注完整，无 mypy/pyright | 加 mypy，先只查基础模块 |
| ruff 规则 | `F,E,W,I` | 加 `B`、`SIM`、`RUF` |
| 覆盖率 | 无 | 加 coverage，先只报告 |
| `except Exception` | 38 处（incremental 17 / cli 9 / core 7） | 逐个收窄 |
| 日志器 | 全部 `getLogger("WW_Manager")` | `getLogger(__name__)` |
| `__version__` | `metadata.version()` 在 import 期（`cli.py:31`） | 加 `PackageNotFoundError` 回退 |

### 评审中排除的结论

- `chunk_repair.file_md5`（`chunk_repair.py:88`）**不是**重复实现，它只是
  `verify.file_md5` 的转发，无需处理。
- `verify.py` 是全项目质量最高的模块（`check_files` 的 docstring 记录了"曾有三份实现"的动机），
  `_PROGRESS_FLUSH` 与"大文件先提交"的排序都有测量支撑，不做改造。

## 托管文件布局

旧版把状态、缓存和下载目录直接摊在用户游戏根目录：

```
<game>/wwm_resource_state.json          <game>/wwm_md5_cache.json
<game>/wwm_md5_cache_resource_hd.json   <game>/wwm_server_diff_cache/
<game>/.ww_manager_cache/               <game>/.incremental_download/
<game>/launcherDownloadConfig/*.json    ← 这个目录也是本工具建的
```

新版只留两个条目：游戏原生的 `launcherDownloadConfig.json`，以及工具私有目录：

```
<game>/launcherDownloadConfig.json      # 游戏原生，工具只读写不拥有
<game>/.ww_manager/
├── state.json                          # 档位、分包版本、incomplete 标记
├── md5_cache.json                      # 全量校验摘要缓存
├── md5_cache_resource_{sd,hd,uhd}.json
├── tiers/{common,sd,hd,uhd}.json       # 档位安装标记
├── diff_cache/                         # 官服/B 服切换差异缓存
├── cache/                              # 校验与回退下载临时区
└── download/                           # 增量包下载与解包区
```

迁移在 `WGameManager.__init__` 里一次完成（`Workspace.migrate()`），规则：

- 只搬 `layout.LEGACY_PATHS` 登记的文件，不碰游戏原生配置；
- 目标已存在则保留目标、跳过源（不覆盖、不删用户数据）；
- 旧路径是软链接时跳过，防止把目录外的东西搬进来；
- 单个文件失败只记警告，不中断运行；
- 旧目录搬空后才删除（`launcherDownloadConfig/` 里若有用户自己的文件则保留）。

`scripts/setup-linux.sh` 生成的 `run_ww` 同时认新路径与旧路径，迁移前后都能读到档位。

## 目标结构

验收标准是三个问题：**规则在哪、有哪些用例、看哪里**。目录名要能直接读出职责，
依赖只能向下——不靠注释和记忆维持层次。

```
ww_manager/
├── cli.py              # 只做 typer 装配：9 个命令各 3~10 行，转手交给 commands/（512 行）
├── commands/           # ── 用例：一问「有哪些用例」就看这里 ──
│   ├── update.py       #   ww update        自身更新（PyPI）
│   ├── status.py       #   ww status        现状汇报
│   ├── sync.py         #   ww sync / ww download   全量资源比对与修复、指定档位安装
│   ├── resource.py     #   ww resource      档位交互菜单/卸载
│   ├── checkout.py     #   ww checkout      服务器切换
│   ├── incremental.py  #   ww incremental / predownload  增量预下载与应用
│   ├── interactive.py  #   菜单的连接件：终端能否交互、失灵时降级走直连（不是用例）
│   └── log.py          #   ww log           客户端日志
├── game/               # ── 规则：一问「规则在哪」就看这里（零 IO，除了读本地文件）──
│   ├── launcher.py     #   启动器配置读取 + 渠道（appId → cn/global/bilibili）
│   ├── logs.py         #   客户端日志读取与解密（原 core 内联）
│   ├── servers.py      #   入口列表 / CDN 节点 / 清单地址（纯判断，网络由调用方注入）
│   ├── official.py     #   官方索引 schema 归一化（最易变，schema:1 版本位）
│   ├── tiers.py        #   SD/HD/UHD 档位语义、互斥、版本登记
│   └── hashes.py       #   本地文件摘要缓存（原 MD5Cache）
├── incremental/        # ── 增量补丁子系统：协议 / 补丁器 / 引擎 / 调度 / 运行状态 ──
│   ├── protocol.py     #   patchConfig 解析、krpdiff 与资源 URL 拼接、分组大小（纯函数）
│   ├── appliers.py     #   krpatch / hpatchz 获取与环境检查
│   ├── engine.py       #   plan / prepare / apply / verify 流水线（IncrementalManager）
│   ├── scheduler.py    #   run_apply_jobs / DownloadBatch（线程池与进度汇总）
│   ├── run.py          #   ApplyRun（一次 apply 的可变状态）/ ApplyStats（累计统计）
│   └── __init__.py     #   对外重导出：外部只依赖这个入口
├── base/               # ── 外设与地基：只依赖 errors ──
│   ├── errors.py       #   异常层级（零依赖）
│   ├── paths.py        #   托管文件布局（原 layout.py）
│   ├── fs.py           #   路径校验 / 原子写 JSON / 旧布局迁移（原 workspace.py）
│   ├── http.py         #   控制面请求（JSON/HEAD/小文件）
│   ├── download.py     #   数据面下载引擎（Range 分段/续传/预算）
│   ├── chunk_repair.py #   坏块重取
│   ├── verify.py       #   本地文件校验
│   ├── appconfig.py    #   用户级设置（~/.config/ww_manager），原子写
│   └── versions.py     #   版本号比较（纯函数）
└── ui/                 # ── 展示：只依赖 rich，不认识业务类型 ──
    ├── progress.py     #   下载/apply 进度条与统计展示
    ├── menu.py         #   交互菜单组件
    └── report.py       #   apply 迁移结果汇总（原 output.py，命名已改）
```

### 依赖规则（弱耦合的硬约束）

1. `cli → commands → {game, incremental, base, ui}`；反向一律禁止。
2. `game` 与 `base` 不得 import `commands` / `ui`。
3. `game` 不做网络 IO；需要外部数据时由用例取来再传进去。
4. `base` 只依赖 `errors`，不知道游戏概念（档位、服务器、krpdiff 都不认识）。
5. `ui` 不认识业务类型：`ApplyStats.describe()` 这类「规则 + 文案」混在一起的，
   规则留在用例侧，`ui` 只接收已格式化的字符串或纯数字字段。
6. `game` 只允许被 `commands` / `incremental` 依赖 —— 规则变动只往上影响一层。

### 现状 → 目标映射

| 现位置（行数） | 去向 |
|---|---|
| `errors.py` 45 / `layout.py` 100 / `workspace.py` 107 | `base/errors.py` / `base/paths.py` / `base/fs.py` |
| `http.py` 158 / `verify.py` 339 / `chunk_repair.py` 207 / `download.py` 725 | `base/` 同名 |
| `menu.py` 144 / 下载进度条 / apply 进度条与 `ApplyStats` | `ui/menu.py` / `ui/progress.py` |
| `core.py` 1388：`detect_server`/`launcher_info`/日志解密 | `game/install.py` |
| `core.py`：`cdn_node`/`game_index`/`_fetch_server_context`/`_http_get_json` | `game/servers.py` |
| `core.py`：`_normalize_channel_index`/`_base_manifest`/`_tier_manifest` | `game/official.py` |
| `core.py`：`*_resource_tier*`/`_register_installed_tier`/`remind_resource_tiers` | `game/tiers.py` |
| `core.py`：`MD5Cache`（107 行） | `game/hashes.py` |
| `core.py`：`sync_files`/`download_full`/`_cleanup_stale_files` | `commands/sync.py` 用例 |
| `core.py`：`checkout*`/`_compute_diff_sets`/缓存清单 | `commands/checkout/` 用例 |
| `core.py`：`download_incremental`/`apply_incremental`/`verify_new_version` 薄包装 | `commands/incremental.py`，实体在 `incremental/engine.py` |
| `cli.py` 684：9 个 `@app.command` | `commands/*.py`，`cli.py` 只留装配 |
| `incremental.py` 2449 | `incremental/` 五模块（3e 已完成） |
| `resource_updates.py` 563 / `ResourceUpdater` | `commands/`（批量编排属于用例层） |
| `appliers.py` 163（阶段 3 已抽出） | `incremental/appliers.py` |

`core.py` 与 `resource_updates.py` 的循环依赖（`core.py:1378/1384/1413` ↔ `resource_updates.py:10`）
在拆分后自然消失：两者都是用例，不再互相 import。

### 迁移顺序（每层一个提交，全绿后再进下一层）

| # | 搬什么 | 预期 patch 路径变动 |
|---|---|---|
| 3a | `base/`：errors paths fs http download chunk_repair verify | `ww_manager.download`→`base.download`（3）、`ww_manager.http`→`base.http` |
| 3b | `ui/`：menu + 下载/apply 进度条与统计 | `ww_manager.cli.run_resource_menu` 等菜单接缝 |
| 3c | `game/`：从 core.py 抽规则（hashes/launcher/logs/official/tiers） | `ww_manager.core.*`（10） |
| 3d | `commands/`：拆 cli.py 9 命令 + 削 core.py 用例 | `ww_manager.cli.*`（49）、`resource_updates`（4） |
| 3e | `incremental/`：拆包五模块 | `ww_manager.incremental.*`（23） |

测试里的 `patch("ww_manager.X")` 共 89 处；每层只动属于该层的那批，失败能立刻定位到层。

## 分阶段计划与状态

每个阶段完成条件：`ruff check .` 干净 + `python -m unittest discover -s tests` 全绿 + 该阶段列出的验收项。

| 阶段 | 内容 | 状态 |
|---|---|---|
| 1 | `errors.py` / `layout.py` / `workspace.py`；删 `core.apply_incremental_update`；抽 `detect_server()` | 已完成（275 用例绿） |
| 1.5 | 托管文件收口到 `.ww_manager/` + 旧布局迁移（用户需求，插队阶段 2 前） | 已完成（275 用例绿） |
| 2 | `http.py` 收敛 urllib/requests；`DownloadSession` 替代 `download.py` 全局状态 | 已完成（285 用例绿） |
| 3a | `base/` 收拢外设地层（errors paths fs http download chunk_repair verify） | 已完成（287 用例绿） |
| 3b | `ui/` 收拢展示层（menu / 进度条 / 统计文案） | 已完成（287 用例绿） |
| 3c | `game/` 从 `core.py` 抽规则 | 已完成（287 用例绿） |
| 3d | `commands/` 收用例（checkout / resource / sync / incremental） | 已完成 |
| 3e | `incremental/` 拆包：先显式化 ApplyRun，再分 protocol / appliers / engine / scheduler / run | 已完成（306 用例绿） |
| 4 | CI：mypy、ruff `B/SIM/RUF`、coverage 报告 | 已完成（313 用例绿） |
| 5 | 依赖规则守卫：五层 + 装配点的 ast 静态检查（`tests/test_layers.py`） | 已完成 |
| 6 | `cli.py` 收尾：9 个命令体下沉到 `commands/`，菜单连接件独立成 `commands/interactive.py` | 已完成（485 用例绿） |
| 7 | 补 coverage 短板：命令层、base 工具与 apply 流水线的单元测试 | 已完成（573 用例绿，77% → 87.8%） |

### 阶段 1 记录

- 新增 `errors.py`：`WWError` 为根，`NetworkError` / `DiskSpaceError` / `ConfigError` /
  `IntegrityError` / `PatchError` / `IncrementalError` / `DownloadSpaceError`。
  `DownloadSpaceError` 改为 `DiskSpaceError` 的子类，使 download 层抛出的空间错误也能被
  `except DiskSpaceError` 接住（此前需要 core 再包一层）。
- 新增 `layout.py`：托管文件路径、`resource_rel_path()`、`is_diff_resource()`。
  差异缓存常量从 `config.py` 迁入。
- 新增 `workspace.py`：`Workspace.path()`（拒绝绝对路径、`..`、盘符与软链接）与
  `Workspace.write_json()`（原子替换），`WGameManager` 的对应方法改为薄委托，行为与错误信息不变。
- 删除 `core.apply_incremental_update`（无调用者）与其 `check_patch_applier` 导入。
- `cli.py` 三处"读 `launcherDownloadConfig.json` 判渠道"改为 `core.detect_server()`；
  `_local_server()` 复用它并保留"未知即 None"的语义。
- `incremental._resource_rel_path` / `_is_diff_resource` 保留为 `layout` 的别名，兼容既有导入。
- 踩坑记录：`WGameManager.workspace` 必须按当前 `game_folder` 惰性重建——测试与部分调用方
  会直接改 `game_folder`，固定属性会让路径校验指向旧目录（当时表现为 `common.pak` 校验失败）。
  这反过来证明 `game_folder` 可替换是既有契约，重构不能收窄。

### 阶段 1.5 记录（托管文件收口）

- 根目录只剩 `launcherDownloadConfig.json`（游戏原生）和 `.ww_manager/`。
  处理后目录：`state.json`、`md5_cache*.json`、`tiers/`、`diff_cache/`、`cache/`、`download/`。
- `layout.LEGACY_PATHS` 登记 12 条旧路径→新路径映射；`Workspace.migrate()` 在
  `WGameManager.__init__` 里执行一次，幂等、不覆盖已有目标、跳过软链接源、失败只警告。
- `launcherDownloadConfig/<pack>.json` 确认是本工具自己写的档位标记（不是游戏文件），
  移到 `tiers/<pack>.json`；旧目录搬空后 `rmdir`。
- `MD5Cache.save()` 补 `parent.mkdir`：首安装时 `.ww_manager/` 还不存在。
- `scripts/setup-linux.sh` 生成的 `run_ww` 与 `read_tier()` 同时认新旧两套路径。
- 新增 `tests/test_workspace_migration.py`（5 例）：整体搬运、目标优先、幂等、软链接源跳过、
  非空旧目录保留。
- 真机验收（2026-11-26，`~/Games/WutheringWaves`，103 GiB 安装）：先备份到
  `~/backups/ww-manager-state-20261126-230554`（2.9 MB），再 `uv tool install --force .`，
  然后 `ww -p ... status` 触发迁移。结果：
  - 根目录只剩 `.ww_manager/`、`launcherDownloadConfig.json` 与游戏自身文件；
  - 二次 `ww status` 不再产生迁移日志（幂等）；
  - `ww resource` 仍正确读出 HD 3.8.0 已安装；
  - `find_cached_krpatch(.ww_manager/cache/packs/{common,hd})` 均能定位到原生补丁器。
- 顺序教训：必须先升级 PATH 里的 `ww` 再迁移。旧版 2.4.2 看不到新布局，会把 UHD 当成
  未安装而重下数 GB。这条写进了本次验收步骤。

### 阶段 2 记录

- 新增 `http.py`：控制面请求（索引 JSON、HEAD 取大小、补丁器下载、PyPI 版本检查）
  统一 UA/超时/重试。规则：4xx 不重试，429/5xx 与网络错误重试，退避 0.5s→1s；
  `request_json` / `content_length` 失败返回 None，`request_bytes` / `stream_to_file`
  失败抛 `NetworkError`（返回值约定写进了模块 docstring）。
- **数据面不动**：`download.py` 的 Range 分块下载、`chunk_repair.py` 的坏块重取保留自研
  重试与并发预算，外面再套一层通用重试会打乱取消/续传语义。这条边界写进了 `http.py` 开头。
- `WGameManager._http_get_json` 保留为薄委托：`test_server_context.py` / `test_resource_tier.py`
  共 11 处 patch 它，是既有的测试接缝。`incremental._http_get_json`、`_get_krpdiff_size`
  两个私有助手删除，调用方改用 `request_json` / `content_length`。
- 依赖收尾：`requests` 已无调用点（`incremental.py` 曾有三处），与 `certifi`（无任何引用，
  与 `requests` 同一次提交引入）一并从 `pyproject.toml` 移除，`uv lock` 掉了
  requests/urllib3/idna/charset-normalizer。
- `DownloadSession` 收掉 `download.py` 的四个模块级全局（取消事件、活跃计数、连接预算、
  分段参数）。关键设计：参数用惰性 property 跟随模块常量，**不在 `__init__` 里固化**——
  否则测试 `patch.object(download, "SEGMENTS", 4)` 会静默失效（第一版就是这么炸的，表现为
  大文件不走分段）。`slots` 也惰性建池，`reset_connection_budget()` 供测试换池。
  `download_cancelled()` / `cancel_downloads()` 保留为默认 session 的薄包装，CLI 行为不变；
  新增 `session=` 关键字参数，自建 session 与默认 session 的取消互不影响（新增 1 例验证）。
- **计划偏差**：原计划把 648 行的 `download.py` 拆成 `download/` 包，实际改为单模块内按
  「进度条 / 空间检查 / 分段引擎」分节。理由：拆包会让 6 处
  `patch("ww_manager.download.probe_range_support")` / `patch("ww_manager.download.time.sleep")`
  静默失效（patch 的是包属性，实现搬到子模块后就不再生效，测试会「假绿」），
  而 648 行不是当前的痛点（`incremental.py` 2504 行才是）。收益不抵改测试的成本。
- 新增 `tests/test_http.py`（10 例）：gzip 解压、4xx 不重试、5xx 重试到成功、重试耗尽、
  流式落盘与 hasher、HEAD 被拒时返回 None、`request_bytes` 抛 `NetworkError`。

### 阶段 3 记录

- **3d 开始（commands/ 用例层）**：路径经用户拍板——先拆 `core.py` 的用例，`cli.py` 暂不动，
  因为 `tests/` 里有 49 处 `patch("ww_manager.cli.*")`，动 cli 会让这些 patch 静默失效。
- 第一步 `commands/checkout.py`（352 行）：`checkout` + 差异缓存共 13 个方法从 `core.py` 搬出，
  改成**模块级函数，首参是 `CheckoutDeps` 协议**（`typing.Protocol`），
  `core.py` 保留 13 个一行委托。`core.py` 1388 → 895 行。
- **为什么不是 mixin**：第一版写成 `class WGameManager(CheckoutUseCase)`，好处是测试零改动
  （`patch.object(manager, "_fetch_server_context")` 直接命中），但代价是把「checkout 需要管理器
  的哪些属性/方法」变成隐式契约——改 core 属性名不会报错，只在运行时炸。用户指出这点后改成协议：
  - 契约显式写在 `CheckoutDeps` 里，mypy 能查（实测：故意传一个缺属性的类会报
    `Argument 1 has incompatible type`；协议漏声明 `_detect_current_server` 时 mypy 也报了
    `"CheckoutDeps" has no attribute`）；
  - 委托保留方法名，测试里 `patch.object(manager, ...)` 与 `manager._server_cache_path(...)`
    照旧有效，所以测试仍然零改动；
  - 搬走的代码只经由 `deps.<方法名>` 调用，未来换真实协作者对象时只改协议与构造点。
- 附带修正一处失效的 patch 目标：`tests/test_verify.py` 的
  `patch("ww_manager.core.safe_file_md5")` 改为 `ww_manager.game.hashes.safe_file_md5`
  （MD5Cache 已在 3c 搬走，原目标只剩一个没人读的转发名）。
- `tests/test_layers.py` 增加 commands 规则：可 import base/game/ui/config/incremental/commands，
  不得被下层反向 import。
- **3d 第二步 `commands/resource.py`（411 行）**：SD/HD/UHD 档位的预检、安装、校验、切换、
  移除、提醒共 15 个函数从 `core.py` 搬出，首参 `ResourceDeps`；`core.py` 895 → 665 行。
  同一套做法：`core.py` 留 15 个一行委托，`manager.download_resource_tier(...)`、
  `patch.object(manager, "_prepare_resource_tier")` 等接缝全部原样有效。搬走后仍留在
  `core.py` 的是「多用途的托管状态读写」：`_managed_path`、`_read_local_config`、
  `_write_local_json`、`_read_resource_state`、`_record_resource_pack`、磁盘空间三件套。
- 两处测试改动，都是搬移后**必然失效**的 patch 目标（不是顺手改）：
  - `tests/test_resource_tier.py` 2 处 `patch("ww_manager.core.shutil.disk_usage")`
    → `patch("ww_manager.base.download.shutil.disk_usage")`。`core` 里已不再 import
    `shutil`，而这 2 个用例靠「patch 模块对象属性会影响所有 import 方」生效，
    必须把目标指到真正调用 `disk_usage` 的模块。
  - `ww_manager.core.logger` 的 5 处 patch 无需改动：新模块用的是同名 logger
    `logging.getLogger("WW_Manager")`，`patch` 打的是 logger 对象的 `warning` 属性，
    拿到的是同一个单例。
- **3d 第三步 `commands/sync.py`（299 行）**：同步序列整段搬出——`sync_files`、
  `download_full`、`_cleanup_stale_files`（改名为本模块内的 `cleanup_stale_files`，
  外部无调用点），并把两处内联判断抽成有名字的函数：`_hd_in_base_manifest`
  （3.8 起 HD 走独立 resourcePacks，老 index 才并进全量清单）与 `_pack_versions_match`
  （公共包/画质包/index 三者版本必须一致，否则拒绝组合安装）。
  模块 docstring 把这套顺序写成 6 步，因为顺序本身就是正确性的一部分：
  只读校验 → 合计空间检查 → 写文件前标"更新未完成" → 复核 → 登记版本 → 清理旧文件。
  `core.py` 665 → 484 行，三个方法各留一行委托。
- `core.py` 的 `WWError` 等异常改成显式 `__all__` 重导出：`cli.py` 与 4 个测试仍从
  `ww_manager.core` 取异常类型，搬走 sync 后 core 自己不再用 `WWError`，
  ruff 的 F401 会把它当无用导入删掉，进而打断这些导入。写进 `__all__` 才是稳定做法。
- **3d 第四步 `commands/incremental.py`（77 行）+ `commands/resource_updates.py`**：
  三个薄包装（`download_incremental` / `apply_incremental` / `verify_new_version`）搬出，
  `core.py` 484 → 438 行；`resource_updates.py` 从顶层移进 `commands/`（562 → 589 行，
  新增 27 行 `UpdaterDeps` 协议）。移动理由：它是用例而不是引擎，原本
  `from .core import WGameManager` 造成「用例在导入期反向依赖编排器」，也让
  `test_layers` 的 commands 规则立刻抓到违规（`禁止 import ww_manager.resource_updates`）。
  现在 `ResourceUpdater.owner` 的契约写成 `UpdaterDeps` 协议（19 个成员），
  `core.py` 不再出现在它的导入链里。
- 顺带修复：2 处 `patch("ww_manager.core.IncrementalManager")` →
  `patch("ww_manager.commands.incremental.IncrementalManager")`——老引擎的回退路径
  已经搬到用例层，patch 原目标后只剩空名字。

- **3c 完成（game/ 落地）**：`core.py` 从 1388 行降到 1137 行，抽出的规则模块：
  - `game/hashes.py` —— MD5Cache（按 mtime_ns/ctime_ns/size 判新鲜）
  - `game/launcher.py` —— `detect_server`（读 launcherDownloadConfig.json 的 appId）
  - `game/logs.py` —— `_LOG_HEAD` / `decrypt_client_log` / `is_log_encrypted`
  - `game/official.py` —— `normalize_channel_index`、`base_manifest`、`tier_manifest`
  - `game/tiers.py` —— `RESOURCE_TIERS`、`validate_tier`
- **命名返工**：第一版叫 `game/install.py`，但内容是日志解密与渠道判定，与「安装」无关；
  用户指出后拆成 `launcher.py` + `logs.py`。
- 清单校验函数从方法变成自由函数，把 `self._managed_path` 显式传成 `managed_path` 参数，
  规则代码因此不持有管理器引用；`core.py` 保留三行委托，调用点与测试一行没改。
- `config.py` 地位经用户拍板：仍是「游戏侧数据表」的唯一入口（服务器/CDN/资源路径/版本解析/
  APPID 映射）；只有 `~/.config/ww_manager/config.json` 的读写移到 `base/appconfig.py`。
  依赖守卫因此仍允许 `game` import `ww_manager.config`（纯数据 leaf）。

- **3b 完成（ui/ 落地）**：`menu.py` 整体搬到 `ui/menu.py`；从 `incremental.py` 搬出
  四个列组件、`GroupActivityTracker`、`create_apply_progress`、`emit_progress_log`
  到 `ui/progress.py`，以及 `report_apply` 到 `ui/report.py`。`ApplyStats` **没搬**：
  它数的是业务结果，只是 `describe()` 输出人话，留在引擎里。
- 重命名去掉前导下划线：`_GroupActivityTracker` `_group_description` `_emit_progress_log`
  → `GroupActivityTracker` `group_description` `emit_progress_log`（跨模块使用，不该是私有名）。
- **base → ui 的方向问题**：下载进度条原本长在 `base/download.py`（`RainbowBarColumn`、
  `RAINBOW_COLORS`、`create_download_progress`），外设层因此认识终端。处理方式：
  - 三样东西搬到 `ui/progress.py`；
  - `base/download.py` 不再创建默认进度条：`batch_download(progress=None)` 现在真的不渲染
    （原来是自动造一个），用 `nullcontext()` 包住 `with` 块；
  - 文件名上色不靠引擎：`ui` 提供 `RainbowTaskProgress(Progress)`，在 `add_task` 里
    按任务号上色。引擎只把文件名交出去，四个调用点一行没改。
- `tests/test_layers.py` 规则扩到 `ui/`：只允许 `ww_manager.base.*` 与 `ww_manager.ui.*`；
  `if TYPE_CHECKING:` 块放行（`ui/report.py` 只是借 `ApplyStats` 做类型标注）。
- 未动：`core.py:367` 里还有一段自建 `Progress`（档位检查进度），归 3d 拆 `commands/` 时处理。

- **3a 完成（base/ 落地）**：`errors` `paths` `fs` `http` `download` `verify` `chunk_repair`
  七个模块用 `git mv` 进 `src/ww_manager/base/`，全仓（src + scripts + tests）改 import 路径，
  不加兼容 shim——这个包不是库，旧路径直接消失比留一层转发更干净。
- 改名两处：`layout.py` → `base/paths.py`、`workspace.py` → `base/fs.py`（原名说的是「文件名叫什么」，
  新名说的是「干哪类活」）。包内 docstring 里的 `:mod:ww_manager.download` 一类旧引用同步改掉。
- **依赖方向守卫**：新增 `tests/test_layers.py`（ast 静态扫 import，含相对导入的绝对化）。
  现在只守 `base/` 一条规则：只能依赖 `ww_manager.base.*`。后续 3b–3e 把同样规则加进去即可，
  比引入 import-linter 少一个依赖。已验证该测试能抓住 `from ww_manager.core import X`
  与 `from ..core import Y` 两种写法。

- **布局重定（用户要求）**：第一版目标结构仍是一堆平铺 `.py`（技术上按错误/路径/网络分层），
  看不出职责。改为按「规则 / 用例 / 外设 / 展示」四类分包，验收标准固定为三问：
  规则在哪（`game/`）、有哪些用例（`commands/` 一命令一文件）、看哪里（依赖只能向下）。
- 先落一步：`appliers.py`（163 行）已从 `incremental.py` 抽出（`check_wine_available` /
  `check_hpatchz_requirements` / `get_hpatchz_path` / `find_cached_krpatch` /
  `get_krpatch_path` / `check_patch_applier` + `HPATCHZ_*` / `KRPATCH_*` 常量），
  3e 拆包时移入 `incremental/appliers.py`。
- **重导出救不了 patch 目标**（早先的判断在 3e 被推翻，记下来）：`patch("a.b.f")` 改的是
  **`a.b` 模块命名空间里的那个名字**。`incremental/__init__.py` 重导出 `get_hpatchz_path`
  只让 `from ww_manager.incremental import get_hpatchz_path` 能跑，但 `engine.py` 内部调用的是
  `engine` 自己的全局名；patch 包上一份不会影响它 → 测试会假绿。所以 3e 改了 22 处 patch 目标
  （`ww_manager.incremental.get_hpatchz_path` → `...incremental.engine.get_hpatchz_path` 等）。
  重导出的正当用途只有一个：让外部不依赖包的内部布局，而不是保住 patch。

### 3e：增量模块拆包

- **顺序：先显式化状态，再拆文件**。`ApplyRun`（`incremental/run.py`）收掉原先散在管理器上的
  6 个 apply 期字段：`version_info` / `applier` / `krpatch_path` / `hpatchz_path` /
  已验证 staging 集合 + 锁。`prepare_apply` 每次新建一份，顺手修掉「重跑 apply 会继承上次
  已验证记录」的问题。`ApplyStats` 同放这里——它数业务结果，只是 `describe()` 说人话。
- 拆包结果（`git mv`，旧 `incremental.py` 变为 `incremental/engine.py`）：
  - `protocol.py` 85 行纯函数：`merge_patch_configs` / `pick_patch` / `build_index_url` /
    `build_krpdiff_url` / `group_size` / `join_resource_url` / `resource_base_for_item`；
    引擎里的同名方法全部变成一行委托（保留 patch 接缝）。新增 `tests/test_incremental_protocol.py`
    19 例直接测这层，不需要起管理器或联网。
  - `scheduler.py` 228 行：`run_apply_jobs(...)` 从方法改成模块级函数（它本来就不用 `self`，
    作业是 `(engine, group)`）+ `DownloadBatch`；`APPLY_MAX_WORKERS` 跟着搬进来，防止
    scheduler ↔ engine 循环 import。
  - `engine.py` 1905 行：只剩流水线本体（plan / prepare / apply / verify）。
  - `__init__.py` 只做重导出，`__all__` 20 个名字，外部（`core` / `commands` / `ui/report.py`）
    的 import 一行未改。
- 为何不把 engine 再拆成 apply/download/verify：那些方法读写同一批实例状态（目录、索引缓存、
  staging 路径），拆成模块级函数就变成「一个 deps 对象被十个函数改」，比现在更难看清楚。
  先拆纯逻辑，剩下的是真·状态机，等它再变才拆。

### 阶段 4/5 记录（质量门禁）

- **ruff 规则扩围**：`select` 从 `F,E,W,I` 加到 `F,E,W,I,B,SIM,RUF`；忽略 `RUF001/2/3`
  （「形近字符」检查，中文全角标点会被当成笔误），测试目录忽略 `SIM117`（嵌套 `with`
  在测试里是「先准备 patch，再断言」两层意思）。初查 35 项，处置：
  - `B904` ×8：`cli.py` 6 处 `raise typer.Exit(1)` 改成 `from None`（CLI 不该打印调用栈），
    `incremental/appliers.py` 1 处改成 `from e`（保留原因）。
  - `B905` ×4：`zip(..., strict=True)`（chunk_repair 三处按分块表逐项配对，长度必须一致）。
  - `SIM102` ×6：合并嵌套 `if`；`resource_updates` 与 `official.py` 里各自先绑
    `index_changed` / `is_tier_file` 局部变量，避免把判断压成看不清的一行。
  - `SIM105` ×3：`try/except OSError: pass` → `contextlib.suppress(OSError)`。
  - `B017` ×1：`assertRaises(Exception)` → `assertRaises(NetworkError)`（原来的写法任何异常都算过）。
- **mypy 引入**（dev 依赖 `mypy`），范围是全包：`files = ["src/ww_manager"]` +
  `mypy_path = "src"` + `explicit_package_bases`，并给包加 `py.typed`，否则包内互相导入
  会被当成「已安装但缺 stub 的第三方库」而跳过。`check_untyped_defs = true`。
  **首轮报 26 个错误，全部是 3a–3d 手写的 `*Deps` Protocol 与 `WGameManager` 对不上**——
  也就是说那些协议此前没有任何静态检查，只是「碰巧能跑」。根因四条：
  - `core.py` 里 `self._launcher_info = None` 等三个惰性字段没写注解，mypy 推断成 `None`；
  - Protocol 把 `launcher_info` / `game_index` / `cdn_node` 声明成可写属性，而它们在
    `WGameManager` 上是只读 property → 协议里也必须是 `@property`；
  - `detect_server(game_folder, default="cn")` 的默认值保证不返回 None，但无 overload，
    CLI 三处 `WGameManager(path, server)` 被判成 `str | None` → 补两个 `@overload`；
  - 类型不精确处：`DigestCacheLike.get` 实际会返回 `Optional[str]`（文件不存在）、
    `DownloadBatch` 收子类列表需 `Sequence`、`config["api_urls"]` 遍历要 `str()` 归一。
- **coverage 引入**（dev 依赖 `coverage`），`branch = true`，CI 只打印不卡阈值。
  首轮总数 **77%**，短板即是「测试通过但没走到」的地方：
  `game/logs.py` 17%（日志解密）、`commands/incremental.py` 36%（新旧引擎分流）、
  `incremental/appliers.py` 34%（krpatch 下载与校验）、`incremental/engine.py` 64%。
  这份名单就是下一步补测试的顺序。
- **依赖守卫扩到全部五层**：`tests/test_layers.py` 从只守 `base/` 扩到
  `base` / `ui` / `game` / `incremental` / `commands` 五条规则 + 顶层 `config.py` 不得依赖内部模块
  + 「除 `core.py`/`cli.py` 外谁都不许 import 装配点」。同时新增 `GuardItselfTest` 5 例，
  用临时目录验证守卫真的能抓住绝对/相对/`TYPE_CHECKING` 三种写法——假绿比没有守卫更糟。

### 阶段 6 记录（拆 cli.py）

- `cli.py` 686 → 512 行，九个命令体全部下沉：`update` / `status` / `log` 各成一个文件，
  `predownload` 与 `incremental` 共用 `_run_incremental`。剩下的 512 行里大头是 typer 选项声明，
  不是逻辑。
- 新增 `commands/interactive.py`（154 行）：菜单的连接件（`interactive_terminal`、
  `require_interactive`、`select_server`、`select_tier`、`run_resource_menu`、
  `confirm_resource_removal`、`local_server`、`TIER_NAMES`）。它不是用例，而是
  「终端能不能交互、失灵时降级走直连」的判断；放进 `cli.py` 就会把 `cli` 变成第二个 `ui`。
- **装配点故意留在 `cli.py`**：`WGameManager`、`load_app_config`、`get_game_path`、
  `setup_logging`、`_auto_install_completion` 是测试注入的接缝（`patch("ww_manager.cli.*")`
  共 21 处），搬进 commands 只会让既有测试静静失效。归属规则：**构造依赖**留在装配点，
  **判断与流程**下沉。
- `ww update` 的仓库判定从「看目录像不像」改成认 `git -C <path> remote get-url origin`
  输出里的 `wutheringwaves-cli-manager`：用户同时开着别的 git 仓库时，按目录名猜会拉错仓。
- `ww log` 拆成 `client_log_path()` 与 `gacha_url(log_file)` 两半：「日志不存在」由 CLI 判断，
  好给不同提示；读不出链接（未在游戏里打开抽卡记录）仍返回 `None`。
- `ww status` 的非交互分支需要一张档位表，`render_tier_table()` 因此放在 `commands/status.py`
  而不是 `cli.py`——它输出的是「本地安装记录」这个业务结论。
- 回归：`status` 曾把配置里被手改成数字的 `latest_available_version` 当真，输出
  `2.3.1 → 123（可更新）`；改为 `isinstance(latest, str)` 才比较。
- 测试 patch 目标跟着搬：`ww_manager.cli._interactive_terminal` →
  `ww_manager.commands.interactive.interactive_terminal`、`build_selection_menu` 同理、
  `_local_server` → `local_server`（改名去下划线，因为跨模块使用）。

### 阶段 7 记录（补 coverage 短板）

- 77.0% → **87.8%**，313 → 573 用例。按「脱离外部资源也能判断」的原则挑测试对象：
  `tests/test_workspace.py`（越界/软链/原子写）、`tests/test_incremental_engine_units.py`
  （版本判定、补丁条目匹配、URL 拼接、超时公式、补丁器选择、替换回滚）、
  `tests/test_client_logs.py` 与 `tests/test_command_log.py`（日志解密）、
  `tests/test_checkout_command.py`（差异缓存与全量同步的派发）、
  `tests/test_cli_startup.py`（PyPI 探测与补全自装）、`tests/test_config_and_diff.py`
  （`parse_major_minor`、两服清单三分区）、`tests/test_chunk_repair.py` 追加清单校验路径。
- **apply 流水线不靠真实 krpdiff 也能测**：补丁器只是个遵守命令行约定的子进程，
  用假的 krpatch 脚本（`tests/test_apply_pipeline.py`）就能把整条链跑完——
  `prepare_apply` → krpatch 调用 → staging → 覆盖游戏文件 → 删除废弃补丁 →
  登记版本 → 清下载目录，每一步都真的写文件。同一套用例继承到 hpatchz 分支（wine），
  只把「跑子进程」换成桩。`_run_hpatchz` 单独测：wine/Windows 两种命令拼装、
  超时、wine server 抢锁重试、其它退出码不重试。
  `tests/test_verify_new_version.py` 接上 apply 的收尾（`ww sync --new`）：校验、
  缺/坏文件的修复、修复失败不登记版本。engine 从 71% 到 **84.3%**。
- **只剩两类不测**：`incremental/appliers.py` 里的 `get_krpatch_path` /
  `get_hpatchz_path` /
  `find_cached_krpatch`（要真实下载二进制，用户明确不跑）；`engine.py` 剩下的 15%
  集中在 `plan_download` 与修复下载（下载侧，不是 apply）。
- **patch 目标又一次撞到直连导入**：`engine.py` 写的是
  `from ww_manager.incremental.appliers import get_krpatch_path`，所以
  `patch("ww_manager.incremental.appliers.get_krpatch_path")` 静默失效；必须 patch
  `ww_manager.incremental.engine.get_krpatch_path`。这与 3e 那条「重导出救不了 patch 目标」
  是同一件事的另一种写法：`from x import f` 把名字绑在**使用方**模块里。
- **同一个方法不能二次 `autospec`**：setUp 已把 `_download_full_file_to_stage` 打成桩，
  用例里再 `patch.object(..., autospec=True)` 会报 `Cannot spec a Mock object`；
  要换行为只能 `autospec=False` 或直接改 `return_value`。
- 顺手把 `parse_major_minor(version: Optional[str])` 的注解改准：实现本来就接受 `None`/空串。

## 不考虑的方向

- **改 async**：I/O 全在线程池 + rich 进度条上，`_download_segmented` 的
  重试/回滚/信号量逻辑（`download.py:333-366`）重写等于重做一遍等价正确性，收益为零。
- **pydantic 解析官方 index**：官方 schema 在 3.8 变过一次（`_full_resource_base` 的 docstring
  即证据），手写防御性解析 + `schema: 1` 版本位比"严格即崩"更合适。
- **拆成多进程/服务**：单机 CLI，没有第二个部署单元。

## 证据索引

| 结论 | 证据 |
|---|---|
| 编排协议隐性 | `resource_updates.py:484-504` |
| 6 参数 IO 端口 | `incremental.py:1428-1436`、闭包 `incremental.py:1312-1340` |
| 全局下载状态 | 阶段 2 已消除；`download.py` 的 `DownloadSession` 接替原 `download.py:64-79` |
| 异常同名不同基类 | `core.py:83` vs `download.py:129`；`resource_updates.py:424` 降级 |
| 死代码 | `core.py:1350` 零调用者 |
| 双轨入口 | `incremental.py:1011/1226/1404` 只被测试调用 |
| 循环依赖 | `core.py:1378/1384/1413` ↔ `resource_updates.py:10` |
| 测试可达性 | `plan_download`←`test_download_paths`+`test_resource_updates`；`run_apply_jobs`/`migrate_outputs`←`test_resource_updates`；`_apply_single_group`←`test_krpatch` |
| 最长函数 | `_apply_single_group` 204 / `verify_new_version` 191 / `plan_download` 180 / `download_single_file` 181 / `sync_files` 139 |
