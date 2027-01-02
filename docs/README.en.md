<div align="center">
  <h1>WutheringWaves CLI Manager</h1>
  <h3>Command-line manager for Wuthering Waves</h3>
  <a href="https://python.org"><img src="https://img.shields.io/badge/Python-3.13%2B-blue.svg" alt="Python 3.13+"></a>&nbsp;<a href="https://github.com/astral-sh/uv"><img src="https://img.shields.io/badge/Tool-uv-purple.svg" alt="uv"></a>&nbsp;<img src="https://img.shields.io/badge/Version-2.5.10-brightgreen.svg" alt="version 2.5.10">
</div>

<p align="center">
  <img src="images/hero.en.webp" alt="ww-manager command examples" width="720">
</p>

A command-line tool for downloading the Wuthering Waves client, updating and repairing files, managing quality packs, and switching servers.

This project only downloads, updates, and manages client files. It does not launch the game. See [Launching the game](#launching-the-game) below.

[中文](../README.md)

> [!WARNING]
> v2.5.0 is a large update: the directory layout migration, global-server switching and the clean command all changed, so behavior may differ from earlier versions, and `patch` mode needs more temporary space on filesystems without reflink.
> Make sure your game directory is recoverable before upgrading. If something breaks, run `ww status` first and report it on [Issues](https://github.com/timetetng/wutheringwaves-cli-manager/issues) with the tool version, your OS and the steps to reproduce.

## Installation

### uv (recommended)

Install uv if you do not already have it:

```bash
# Linux / macOS
curl -LsSf https://astral.sh/uv/install.sh | sh
```

```powershell
# Windows PowerShell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Reopen your terminal, then install this tool:

```bash
uv tool install ww-manager
```

### AUR

```bash
yay -S ww-manager
```

### From source

Requires Git and uv:

```bash
git clone https://github.com/timetetng/wutheringwaves-cli-manager.git
cd wutheringwaves-cli-manager
uv tool install .
```

### Updating and uninstalling

Update the tool:

```bash
ww update
```

Uninstall a uv installation, including the source installation above:

```bash
uv tool uninstall ww-manager
```

Uninstall an AUR installation:

```bash
yay -R ww-manager
```

## Quick start

Specify your game installation directory on first use. The tool remembers this path:

```bash
ww -p "$HOME/Games/WutheringWaves" download
```

Use the menus to select a server and quality tier, then confirm to download. You can also use an existing game directory; valid files are reused.

Windows path example:

```powershell
ww -p "D:\Games\WutheringWaves" download
```

Check the current status:

```bash
ww status
```

You do not need to specify the path again. To change directories, use `-p` with the new path.

## Launching the game

Pass the launch argument for an installed quality tier:

| Tier | Launch argument |
|---|---|
| SD · Smooth | `-krqlv=sd` |
| HD · High | `-krqlv=hd` |
| UHD · Ultra | `-krqlv=uhd` |

For example, use `-krqlv=hd` after installing HD. Changing the tool's default tier does not automatically change your game launch configuration.

For Linux launch instructions and troubleshooting, see the [Linux guide](linux.md) (Chinese).

## Common commands

| Command | Purpose |
|---|---|
| `ww download` | Download the client; select a server and quality tier in the menus |
| `ww resource` | Manage quality packs |
| `ww checkout` | Switch servers |
| `ww status` | Show game and tool status |
| `ww predownload` | Download an incremental update |
| `ww predownload --apply` | Apply a downloaded incremental update |
| `ww sync` | Verify and repair the common pack and the current quality tier |
| `ww clean` | Clean server diff caches, predownload and patch caches, graphics resources and md5 verification caches; uninstall the game body when a single server is present |
| `ww config` | Show and change user-level settings such as the UI language |
| `ww log` | Get the gacha history link |
| `ww update` | Update the tool |

`download`, `resource`, and `checkout` open menus when called without arguments. You can also specify arguments directly:

```bash
ww download bilibili HD
ww resource UHD
ww checkout cn
```

Use ↑↓ to select, Enter to confirm, and Esc to cancel. In the resource menu, press `d` to delete the highlighted tier; confirmation is required.

Server arguments: `cn` for the official Chinese server, `bilibili` for the Bilibili server, and `global` for the international server. Show the available options with `--help`:

```bash
ww --help
ww resource --help
```

## Configuration and language

`ww config` without arguments lists every setting, its effective value, and where it comes from; pass a key and a value to write it:

```bash
ww config lang en            # switch the UI to English; values are zh and en
ww config download.workers 12
ww config checkout.cache_mode patch   # global cache mode: full, patch or auto
ww config remind.incremental false    # disable update reminders after commands
ww config remind.desktop true         # also enable Linux desktop notifications
ww config --unset lang
```

Environment variables take precedence over `~/.config/ww_manager/config.json`, and the file takes precedence over defaults. Output falls back to tab-separated plain text when stdout is not a terminal; add `--json` for structured output.

When a command finishes, ww checks locally cached game incremental packages and newer tool versions, showing a reminder panel in interactive terminals when an update is available. `remind.incremental` is the master switch, and `remind.desktop` also sends a Linux desktop notification.

## Incremental updates and verification

On Linux x86_64 incremental updates use a native applier, [krpatch](native/krpatch/README.md), which reads the old files in place and needs no wine + `hpatchz.exe`. The binary is downloaded and sha256-verified on first use, and every output is checked against the official manifest's md5. It falls back to wine automatically when unavailable.

`ww sync` checks the common manifest plus the current tier's `resourcePacks.<tier>` manifest, so both the common pack and quality packs are verified and missing files are fetched; use `ww resource <tier>` to repair a single tier. Hashing is skipped when the manifest and file sizes are unchanged since the last check; pass `ww sync --recheck` to force a full rehash.

## Server switching and cache modes

All three servers share most of the game body, and a cached switch takes seconds. The global cache mode comes from `ww config checkout.cache_mode` and defaults to `full`; the first switch between the Chinese servers and `global` (`checkout` to `global`, or back to `cn` / `bilibili`) opens a menu to choose it and saves the choice, unless it is already configured:

- `full` keeps both servers' complete caches, fastest to switch, **seconds**, using little extra space on filesystems with reflink support (such as btrfs) and close to a full copy otherwise;
- `patch` (experimental) keeps only patches and necessary whole files, uses less disk after the switch, and is slower, **minutes**; the files it overwrites are copied into a staging directory first, so on filesystems without reflink `full` is the better choice;
- `auto` chooses by filesystem;
- pass `--cache-mode` to override this run only; later switches use `ww config checkout.cache_mode`.

## Further documentation

- [Architecture and layering](architecture.md) (Chinese)
- [Linux launch instructions and troubleshooting](linux.md) (Chinese)
- [Running the official launcher on Linux](wuwa-launcher.md) (Chinese)
- [Update process for game resource index addresses (appKey)](launcher-index.md) (Chinese)

## Feedback

Open an Issue with the command you ran, the tool version, and relevant logs. Pull requests are also welcome.

## Acknowledgements

- [WutheringWavesTool](https://github.com/leck995/WutheringWavesTool)
- [LutheringLaves](https://github.com/last-live/LutheringLaves)
- [wuwa-uhd-tool](https://github.com/TianXyousa/wuwa-uhd-tool)
- [Wuthering-Waves-Official-Bilibili](https://github.com/Hurry1027/Wuthering-Waves-Official-Bilibili)
- [GE-Proton](https://github.com/GloriousEggroll/proton-ge-custom)
- [dwproton](https://dawn.wine/dawn-winery/dwproton/releases)

## License

Released under the [MIT License](LICENSE), copyright belongs to timetetng. You may use, modify, and redistribute it freely as long as the copyright and license notices are kept; the software is provided "as is", without warranty of any kind.

Using this tool may run against the game client's or the service terms' limits, and you bear that risk yourself. This project is not affiliated with Kuro Games; trademarks and game assets belong to their respective owners.
