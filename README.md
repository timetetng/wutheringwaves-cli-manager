<div align="center">
  <h1>WutheringWaves CLI Manager</h1>
  <h3>鸣潮命令行管理器</h3>
  <a href="https://python.org"><img src="https://img.shields.io/badge/Python-3.13%2B-blue.svg" alt="Python 3.13+"></a>&nbsp;<a href="https://github.com/astral-sh/uv"><img src="https://img.shields.io/badge/Tool-uv-purple.svg" alt="uv"></a>&nbsp;<img src="https://img.shields.io/badge/Version-2.5.10-brightgreen.svg" alt="version 2.5.10">
</div>

<p align="center">
  <img src="docs/images/hero.webp" alt="ww-manager 命令示例" width="720">
</p>

鸣潮命令行管理工具，用于下载客户端、更新和修复文件、管理画质资源包及切换服务器。

本项目只负责客户端的下载、更新和文件管理，不负责启动游戏。启动方式见下方[启动游戏](#启动游戏)。

[English](docs/README.en.md)

> [!WARNING]
> v2.5.0 是跨度较大的更新：涉及项目结构重构、国际服 checkout 实现和清理命令等，升级后可能出现与旧版本不同的行为，如校验缓存需要重新构建；
> 升级前请确认配置目录已经备份；遇到问题先运行 `ww status` 看现状或使用 AGENT 排查，再到 [Issues](https://github.com/timetetng/wutheringwaves-cli-manager/issues) 反馈，附上工具版本、系统信息和复现步骤。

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
| `ww clean` | 清理服务器差异缓存、预下载和补丁缓存、画质资源与校验md5缓存，单服时可卸载游戏本体 |
| `ww config` | 查看和修改用户级设置，如界面语言 |
| `ww log` | 获取抽卡记录链接 |
| `ww update` | 更新工具 |

`download`、`resource`、`checkout` 不带参数时进入菜单，也可以直接指定参数：

```bash
ww download bilibili HD
ww resource UHD
ww checkout cn
```

菜单使用 ↑↓ 选择、回车确认、Esc 取消。资源菜单中按 `d` 可以删除高亮档位，删除前需要确认。

服务器参数：`cn` 官服、`bilibili` B 服、`global` 国际服。具体可选参数用 `--help` 查看：

```bash
ww --help
ww resource --help
```

## 配置与语言

`ww config` 不带参数时列出全部配置项、生效取值和来源；给出键名与取值即可写入：

```bash
ww config lang en            # 切换英文界面，取值 zh 或 en
ww config download.workers 12
ww config checkout.cache_mode patch   # 国际服缓存策略，取值 full、patch、auto
ww config remind.incremental false    # 关闭命令结束时的更新提醒
ww config remind.desktop true         # 额外开启 Linux 桌面通知
ww config --unset lang
```

环境变量优先于 `~/.config/ww_manager/config.json`，配置文件优先于默认值。标准输出不是终端时退为制表符分隔的纯文本，加 `--json` 输出结构化数据。

命令结束时会检查本地缓存的游戏增量包和工具新版本，有更新时在交互终端显示提醒面板；`remind.incremental` 是提醒总开关，`remind.desktop` 控制是否额外发送 Linux 桌面通知。

## 增量更新与校验

Linux x86_64 上的增量更新默认使用原生应用器 [krpatch](native/krpatch/README.md)：直接读游戏目录里的旧文件，替代原来的 wine + `hpatchz.exe`。首次使用时自动下载并校验 sha256，应用后用官方清单的 md5 逐文件比对。环境不满足时自动回退到 wine。

`ww sync` 以公共清单加当前档位的 `resourcePacks.<tier>` 清单为准，同时校验公共文件与画质包，缺文件会按清单补下；只想修某个档位时用 `ww resource <tier>`。清单与文件大小自上次校验后未变化时跳过哈希复核，需要强制全量重算时用 `ww sync --recheck`。

## 换服与缓存策略

三服共用大部分游戏本体，命中缓存时切换为秒级。国际服的缓存策略由 `ww config checkout.cache_mode` 决定，默认 `full`；国服与国际服之间第一次切换（`checkout` 到 `global`，或从 `global` 切回官/B 服）且没有显式配置过时，会弹出菜单选择并写入配置：

- `full` 保留两服完整缓存，切换最快，**秒级**，在支持 reflink 的文件系统（如 btrfs）上额外占用较小，其他文件系统会接近完整文件大小；
- `patch`（实验性）只保留补丁和必要整文件，切换完成后磁盘占用较小，切换较慢，**分钟级**；切换过程中会把待覆盖的源服文件整份复制到暂存目录，非 reflink 文件系统不如直接使用 `full`；
- `auto` 按文件系统自动选择；
- 切换时传 `--cache-mode` 只覆盖本次，之后用 `ww config checkout.cache_mode` 修改默认。

## 详细文档

- [架构与分层](docs/architecture.md)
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

## 许可证

本项目基于 [MIT 许可证](LICENSE) 发布，版权归 timetetng 所有。你可以自由使用、修改和分发，保留版权声明与许可证声明即可；软件按「现状」提供，不附带任何担保。

使用本工具有可能触发游戏客户端或服务条款的限制，相关风险由使用者自行承担。本项目与库洛游戏（Kuro Games）无关，相关商标与游戏资源归其各自权利人所有。
