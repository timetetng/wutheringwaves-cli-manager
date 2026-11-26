# 架构评审与重构计划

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

`incremental.py:1428`：

```python
def _apply_single_group(self, group, download_dir,
                        log_info, log_warning, log_error,
                        status_callback=None) -> tuple:
```

6 个位置参数，其中 4 个是 IO 端口，调用点在 `incremental.py:1312-1339` 现拼闭包。
`verify.check_files` 的 `progress` 参数同理（内部直接 `progress.advance()` 并改 description）。

**修复**：`GroupReporter` 收口这 4 个回调。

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

```
ww_manager/
├── errors.py           # 异常层级（无依赖）                        [阶段 1]
├── layout.py           # 托管文件路径 + 资源路径规范化（无依赖）      [阶段 1]
├── workspace.py        # 路径校验 / 原子写 JSON / 旧布局迁移          [阶段 1]
├── http.py             # get_json/get_bytes/open_stream + 有界重试   [阶段 2]
├── verify.py           # 不变
├── download/           # session.py / engine.py / progress.py       [阶段 2]
├── incremental/
│   ├── remote.py       # patchConfig 解析、URL 构造                 [阶段 4]
│   ├── appliers.py     # KrpatchApplier / HpatchzApplier            [阶段 4]
│   ├── protocol.py     # PackJob / Group / BatchPlan                [阶段 3]
│   ├── pack.py         # 编排：plan / prepare / migrate              [阶段 3]
│   └── scheduler.py    # run_apply_jobs（自由函数）                  [阶段 3]
├── packs.py            # ResourceUpdater                            [阶段 3]
├── repository.py       # 清单/版本/档位登记                          [阶段 6]
├── commands/           # 每个 CLI 命令一个模块                       [阶段 6]
└── cli.py              # 参数解析 → 调 commands
```

## 分阶段计划与状态

每个阶段完成条件：`ruff check .` 干净 + `python -m unittest discover -s tests` 全绿 + 该阶段列出的验收项。

| 阶段 | 内容 | 状态 |
|---|---|---|
| 1 | `errors.py` / `layout.py` / `workspace.py`；删 `core.apply_incremental_update`；抽 `detect_server()` | 已完成（275 用例绿） |
| 1.5 | 托管文件收口到 `.ww_manager/` + 旧布局迁移（用户需求，插队阶段 2 前） | 已完成（275 用例绿） |
| 2 | `http.py` 收敛 urllib/requests；`DownloadSession` 替代 `download.py` 全局状态 | 已完成（285 用例绿） |
| 3 | `incremental/protocol.py` + `scheduler.py`；`GroupReporter` | 待做 |
| 4 | `incremental/remote.py` + `appliers.py` | 待做 |
| 5 | CI：mypy（窄范围）、ruff `B/SIM/RUF`、coverage 报告 | 待做 |
| 6 | `repository.py` + `commands/`，`core.py` 淡出 | 待做 |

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
