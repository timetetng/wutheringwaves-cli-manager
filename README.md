<div align="center">
  <h1>WutheringWaves CLI Manager</h1>
  <h3>鸣潮命令行管理器</h3>
  <a href="https://python.org"><img src="https://img.shields.io/badge/Python-3.13%2B-blue.svg" alt="Python 3.13+"></a>&nbsp;<a href="https://github.com/astral-sh/uv"><img src="https://img.shields.io/badge/Tool-uv-purple.svg" alt="uv"></a>&nbsp;<img src="https://img.shields.io/badge/Version-2.5.0-brightgreen.svg" alt="version 2.5.0">
</div>

<p align="center">
  <img src="docs/images/cli-preview.webp" alt="命令帮助预览" width="45%">
  <img src="docs/images/download-preview.webp" alt="下载进度预览" width="45%">
</p>

鸣潮命令行管理工具，用于下载客户端、更新和修复文件、管理画质资源包及切换服务器。

本项目只负责客户端的下载、更新和文件管理，不负责启动游戏。启动方式见下方[启动游戏](#启动游戏)。

[English](docs/README.en.md)

## 安装

### uv（推荐）

安装 uv（已安装可跳过）：

```bash
# Linux / macOS
curl -LsSf https://astral.sh/uv/install.sh | sh
```

```powershell
# Windows PowerShell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

安装后重新打开终端，再安装本工具：

```bash
uv tool install ww-manager
```

### AUR

```bash
yay -S ww-manager
```

### 源码安装

需要 Git 和 uv：

```bash
git clone https://github.com/timetetng/wutheringwaves-cli-manager.git
cd wutheringwaves-cli-manager
uv tool install .
```

### 更新与卸载

更新工具：

```bash
ww update
```

卸载 uv 安装的工具（包括上述源码安装方式）：

```bash
uv tool uninstall ww-manager
```

卸载 AUR 安装的工具：

```bash
yay -R ww-manager
```

## 快速上手

首次使用时指定游戏安装目录，工具会记住该路径：

```bash
ww -p "$HOME/Games/WutheringWaves" download
```

按菜单选择服务器和画质档位，确认后下载。已有游戏文件也可以使用此目录，正确文件会复用。

Windows 路径示例：

```powershell
ww -p "D:\Games\WutheringWaves" download
```

查看当前状态：

```bash
ww status
```

后续使用无需重复指定路径。需要更换目录时，再通过 `-p` 指定。

## 启动游戏

启动时需要在参数中指定已安装的画质档位：

| 档位 | 启动参数 |
|---|---|
| SD · 流畅 | `-krqlv=sd` |
| HD · 高清 | `-krqlv=hd` |
| UHD · 极致 | `-krqlv=uhd` |

例如，安装 HD 后使用 `-krqlv=hd`。工具切换默认档位不会自动修改你的游戏启动配置。

Linux 启动方式和常见问题见 [Linux 启动指南](docs/linux.md)。

## 常用命令

| 命令 | 用途 |
|---|---|
| `ww download` | 下载客户端，菜单选择服务器和画质 |
| `ww resource` | 管理画质资源包 |
| `ww checkout` | 切换服务器 |
| `ww status` | 查看游戏和工具状态 |
| `ww predownload` | 下载增量更新 |
| `ww predownload --apply` | 应用已下载的增量更新 |
| `ww sync` | 校验并修复公共文件与当前画质档位 |
| `ww clean` | 清理服务器缓存、下载缓存、画质档位与摘要缓存，单服时可卸载游戏本体 |
| `ww log` | 获取抽卡记录链接 |
| `ww update` | 更新工具 |

Linux x86_64 上的增量更新默认使用原生应用器 [krpatch](native/krpatch/README.md)：直接读游戏目录里的旧文件，不需要 wine + `hpatchz.exe`。首次使用时自动下载并校验 sha256，应用后用官方清单的 md5 逐文件比对。环境不满足时自动回退到 wine。

`ww sync` 以公共清单加当前档位的 `resourcePacks.<tier>` 清单为准，同时校验公共文件与画质包，缺文件会按清单补下；只想修某个档位时用 `ww resource <tier>`。清单与文件大小自上次校验后未变化时跳过哈希复核，需要强制全量重算时用 `ww sync --recheck`。

`download`、`resource`、`checkout` 不带参数时进入菜单，也可以直接指定参数：

```bash
ww download bilibili HD
ww resource UHD
ww checkout cn
```

菜单使用 ↑↓ 选择、回车确认、Esc 取消。资源菜单中按 `d` 可以删除高亮档位，删除前需要确认。

服务器参数：`cn` 官服、`bilibili` B 服、`global` 国际服。

`ww clean` 分五类清理磁盘：各服差异缓存、下载与计划缓存、画质档位、摘要缓存、临时文件。一级菜单选类别，选中后才统计该类别各项的占用。占用分两个口径：可释放（只被这一项引用的数据块，删掉立刻腾出）和共用（reflink 复制或硬链接共享的块，要和另一份引用一起删才释放）。删除前会列出完整路径并要求确认，`--yes` 跳过确认；非交互环境只打印各类占用。删除范围限于 `.ww_manager/` 下的托管目录与档位内容目录。当前正在使用的服务器不能删：切换是把目标服的补丁打在源服文件上，必须先 `ww checkout` 到其它服务器，源服那份资源才不再被引用；切走后再删，效果等价于「只安装现在这一服」。本机只有这一个服时没有别的服要保全，选它改为卸载游戏本体：删掉游戏目录下除 `.ww_manager/` 以外的全部内容（含 `Client/Saved` 里的本地配置与日志），需要手动键入服务器名确认，删完要重新下载才能玩。

国服<->国际服切换：第一次 `checkout` 到国际服（或从国际服切回官/B 服）会弹出缓存策略菜单：
- `full` 保留两服完整缓存，切换最快，**秒级**，在支持 reflink 的文件系统上额外占用较小，其他文件系统会接近完整文件大小；
- `patch` 只保留补丁和必要整文件，磁盘占用较小，切换较慢，**分钟级**；
- `auto` 按文件系统自动选择。选择会保存在游戏目录并沿用；
- 国际服切换时传 `--cache-mode` 可覆盖并修改默认。

查看具体参数：

```bash
ww --help
ww resource --help
```

## 详细文档

- [Linux 启动与常见问题](docs/linux.md)
- [在 Linux 上运行官方启动器](docs/wuwa-launcher.md)
- [游戏资源 index 地址(appKey)的更新流程](docs/launcher-index.md)

## 反馈

使用中遇到问题，可以提交 Issue，附上执行命令、工具版本和相关日志。也欢迎提交 PR.

## 致谢

- [WutheringWavesTool](https://github.com/leck995/WutheringWavesTool)
- [LutheringLaves](https://github.com/last-live/LutheringLaves)
- [wuwa-uhd-tool](https://github.com/TianXyousa/wuwa-uhd-tool)
- [Wuthering-Waves-Official-Bilibili](https://github.com/Hurry1027/Wuthering-Waves-Official-Bilibili)
- [GE-Proton](https://github.com/GloriousEggroll/proton-ge-custom)
- [dwproton](https://dawn.wine/dawn-winery/dwproton/releases)
