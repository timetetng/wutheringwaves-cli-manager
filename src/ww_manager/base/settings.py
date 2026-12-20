"""用户级设置的声明表与读写。

配置文件里未声明的键读写时原样保留。取值优先级为环境变量、配置文件、默认值，
环境变量或文件里的值不合法时记一条警告并退回下一级。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ww_manager.base.appconfig import CONFIG_FILE, mutate_config
from ww_manager.base.errors import ConfigError
from ww_manager.base.i18n import t

logger = logging.getLogger("WW_Manager")

BOOL = "bool"
INT = "int"
FLOAT = "float"
SIZE = "size"
ENUM = "enum"
PATH = "path"
TEXT = "text"

LANGS = ("zh", "en")

_TRUTHY = frozenset({"1", "true", "yes", "on", "y"})
_FALSY = frozenset({"0", "false", "no", "off", "n"})
_SIZE_UNITS = {"k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


@dataclass(frozen=True)
class Option:
    """一个可配置项：键、类型、默认值、覆盖它的环境变量与取值范围。

    env_scale 是环境变量与本项单位之间的倍数，只在 INT 与 SIZE 上生效。
    minimum 与 maximum 都按本项单位比较，maximum 为 0 表示不设上限。
    """

    key: str
    kind: str
    default: Any
    env: str = ""
    choices: Tuple[str, ...] = ()
    minimum: float = 0
    maximum: float = 0
    env_scale: int = 1
    description: str = ""


OPTIONS: Tuple[Option, ...] = (
    Option("lang", ENUM, "zh", choices=LANGS, description="界面语言：zh 中文，en 英文"),
    Option(
        "proxy",
        TEXT,
        "",
        env="WWM_PROXY",
        description="HTTP/HTTPS 代理地址，留空时回退到 http_proxy 等环境变量",
    ),
    Option("default_path", PATH, "", description="不带 --path 时使用的游戏目录"),
    Option("http.timeout", FLOAT, 30.0, minimum=1, maximum=300, description="HTTP 请求超时（秒）"),
    Option("http.retries", INT, 3, minimum=0, maximum=10, description="HTTP 请求重试次数"),
    Option("download.workers", INT, 8, env="WW_DL_WORKERS", minimum=1, maximum=32, description="同时下载的文件数"),
    Option("download.segments", INT, 16, env="WW_DL_SEGMENTS", minimum=1, maximum=64, description="单个大文件的分段数"),
    Option(
        "download.connections",
        INT,
        16,
        env="WW_DL_MAX_CONNECTIONS",
        minimum=1,
        maximum=64,
        description="下载连接数上限",
    ),
    Option(
        "download.segment_threshold",
        SIZE,
        32 * 1024 * 1024,
        env="WW_DL_SEGMENT_THRESHOLD",
        minimum=1024 * 1024,
        maximum=4 * 1024**3,
        description="超过该大小的文件才分段下载，可写 32M",
    ),
    Option(
        "download.stall_seconds",
        INT,
        20,
        env="WW_DL_STALL_SECONDS",
        minimum=5,
        maximum=600,
        description="单段多久没有进展判定为卡住（秒）",
    ),
    Option(
        "download.stall_rate",
        SIZE,
        8 * 1024,
        env="WW_DL_STALL_RATE_KB",
        env_scale=1024,
        minimum=1024,
        maximum=1024**2,
        description="判定卡住的速度阈值，小于该速度视为没有进展",
    ),
    Option(
        "download.global_stall_seconds",
        INT,
        60,
        env="WW_DL_GLOBAL_STALL_SECONDS",
        minimum=10,
        maximum=1800,
        description="所有连接都没有进展多久判定为卡住（秒）",
    ),
    Option("verify.workers", INT, 8, env="WWM_VERIFY_WORKERS", minimum=1, maximum=32, description="校验文件的并行度"),
    Option("apply.workers", INT, 4, env="WWM_APPLY_WORKERS", minimum=1, maximum=16, description="应用增量包的并行度"),
    Option(
        "incremental.pipeline_apply",
        BOOL,
        False,
        description="预下载时在下载期间并发预合并补丁并生成更新文件，不改游戏目录",
    ),
    Option(
        "checkout.cache_mode",
        ENUM,
        "full",
        choices=("full", "patch", "auto"),
        description="国际服切换的缓存策略：full 完整缓存，patch 补丁缓存，auto 按文件系统选择",
    ),
    Option(
        "remind.incremental",
        BOOL,
        True,
        description="更新提醒",
    ),
    Option(
        "remind.desktop",
        BOOL,
        False,
        description="更新通知提醒",
    ),
)

_BY_KEY: Dict[str, Option] = {opt.key: opt for opt in OPTIONS}
# (mtime_ns, size) 到声明项取值的缓存：下载与校验按文件取参数，不能每次读盘。
_file_cache: Optional[Tuple[Tuple[int, int], Dict[str, Any]]] = None


def keys() -> Tuple[str, ...]:
    """返回全部声明过的键，顺序与 OPTIONS 一致。"""
    return tuple(_BY_KEY)


def option(key: str) -> Option:
    """按键取声明；未声明的键抛 ConfigError。"""
    try:
        return _BY_KEY[key]
    except KeyError:
        raise ConfigError(t("未知配置项 {key}", key=key)) from None


def get(key: str) -> Any:
    """解析一个配置项：环境变量、配置文件、默认值依次尝试。"""
    opt = option(key)
    from_env = _env_value(opt)
    if from_env is not None:
        return from_env
    values = _file_values()
    if opt.key in values:
        return values[opt.key]
    return opt.default


def source(key: str) -> str:
    """返回当前取值来自 env、config 还是 default。"""
    opt = option(key)
    if _env_value(opt) is not None:
        return "env"
    if opt.key in _file_values():
        return "config"
    return "default"


def rows() -> List[Tuple[Option, Any, str]]:
    """供列表输出：每个声明项连同当前取值与来源。"""
    return [(opt, get(opt.key), source(opt.key)) for opt in OPTIONS]


def set_value(key: str, raw: Any) -> Any:
    """校验并写入配置文件，返回解析后的值；不合法抛 ConfigError。"""
    opt = option(key)
    value = _check(opt, _parse(opt, raw))
    _write(opt.key, value)
    from ww_manager.base.appconfig import load_app_config

    if _lookup(load_app_config(), opt.key) != value:
        raise ConfigError(t("写入 {path} 失败", path=CONFIG_FILE))
    return value


def unset_value(key: str) -> None:
    """从配置文件删除一个键，父级空字典一并删除。"""
    opt = option(key)
    _delete(opt.key)


def _env_value(opt: Option) -> Optional[Any]:
    if not opt.env:
        return None
    raw = os.environ.get(opt.env, "").strip()
    if not raw:
        return None
    try:
        if opt.env_scale != 1:
            try:
                number = int(raw)
            except ValueError:
                logger.warning(t("环境变量 {env}={raw} 不是整数，忽略", env=opt.env, raw=repr(raw)))
                return None
            return _check(opt, number * opt.env_scale)
        return _check(opt, _parse(opt, raw))
    except ConfigError as e:
        logger.warning(t("环境变量 {env}={raw} 不合法，忽略：{e}", env=opt.env, raw=repr(raw), e=e))
        return None


def _file_values() -> Dict[str, Any]:
    """读取配置文件里声明过的键，不合法或类型不对的项丢弃并告警。"""
    global _file_cache
    try:
        stat = CONFIG_FILE.stat()
    except OSError:
        _file_cache = None
        return {}
    stamp = (stat.st_mtime_ns, stat.st_size)
    if _file_cache is not None and _file_cache[0] == stamp:
        return _file_cache[1]

    from ww_manager.base.appconfig import load_app_config

    data = load_app_config()
    values: Dict[str, Any] = {}
    for opt in OPTIONS:
        raw = _lookup(data, opt.key)
        if raw is None:
            continue
        try:
            values[opt.key] = _check(opt, _parse(opt, raw))
        except ConfigError as e:
            logger.warning(t("配置项 {key} 不合法，使用默认值：{e}", key=opt.key, e=e))
    _file_cache = (stamp, values)
    return values


def _lookup(data: Dict[str, Any], key: str) -> Any:
    node: Any = data
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _write(key: str, value: Any) -> None:
    global _file_cache

    def assign(config: Dict[str, Any]) -> None:
        node = config
        parts = key.split(".")
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        node[parts[-1]] = value

    mutate_config(assign)
    _file_cache = None


def _delete(key: str) -> None:
    global _file_cache

    def remove(config: Dict[str, Any]) -> None:
        parts = key.split(".")
        chain: List[Dict[str, Any]] = [config]
        for part in parts[:-1]:
            child = chain[-1].get(part)
            if not isinstance(child, dict):
                return
            chain.append(child)
        chain[-1].pop(parts[-1], None)
        for depth in range(len(chain) - 1, 0, -1):
            if chain[depth]:
                break
            chain[depth - 1].pop(parts[depth - 1], None)

    mutate_config(remove)
    _file_cache = None


def _parse(opt: Option, raw: Any) -> Any:
    """把原始值转成目标类型，只做转换不做范围检查。"""
    if opt.kind == BOOL:
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in _TRUTHY:
            return True
        if text in _FALSY:
            return False
        raise ConfigError(t("{key} 需要布尔值，用 true 或 false", key=opt.key))
    if opt.kind == INT:
        return _parse_int(raw, opt.key)
    if opt.kind == SIZE:
        return _parse_int(raw, opt.key) if isinstance(raw, int) else _parse_size(raw, opt.key)
    if opt.kind == FLOAT:
        if isinstance(raw, bool):
            raise ConfigError(t("{key} 需要数字", key=opt.key))
        try:
            return float(raw)
        except (TypeError, ValueError):
            raise ConfigError(t("{key} 无法解析为数字：{raw}", key=opt.key, raw=repr(raw))) from None
    if opt.kind == ENUM:
        text = str(raw).strip().lower()
        if text not in opt.choices:
            raise ConfigError(t("{key} 只能是 {choices}", key=opt.key, choices=" / ".join(opt.choices)))
        return text
    if opt.kind == PATH:
        text = str(raw).strip()
        return str(Path(text).expanduser()) if text else ""
    return str(raw).strip()


def _parse_int(raw: Any, key: str) -> int:
    if isinstance(raw, bool):
        raise ConfigError(t("{key} 需要整数", key=key))
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw).strip())
    except ValueError:
        raise ConfigError(t("{key} 无法解析为整数：{raw}", key=key, raw=repr(raw))) from None


def _parse_size(raw: Any, key: str) -> int:
    text = str(raw).strip().lower().replace(" ", "")
    text = text.removesuffix("ib").removesuffix("b")
    unit = 1
    if text and text[-1] in _SIZE_UNITS:
        unit = _SIZE_UNITS[text[-1]]
        text = text[:-1]
    try:
        number = float(text)
    except ValueError:
        raise ConfigError(t("{key} 无法解析为大小：{raw}", key=key, raw=repr(raw))) from None
    if number <= 0:
        raise ConfigError(t("{key} 必须大于 0", key=key))
    return int(number * unit)


def _check(opt: Option, value: Any) -> Any:
    """范围与枚举校验，通过后原样返回。"""
    if opt.kind == ENUM and value not in opt.choices:
        raise ConfigError(t("{key} 只能是 {choices}", key=opt.key, choices=" / ".join(opt.choices)))
    if opt.kind in (INT, SIZE, FLOAT):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(t("{key} 需要数字", key=opt.key))
        if value < opt.minimum:
            raise ConfigError(t("{key} 不能小于 {limit}", key=opt.key, limit=_fmt_limit(opt, opt.minimum)))
        if opt.maximum and value > opt.maximum:
            raise ConfigError(t("{key} 不能大于 {limit}", key=opt.key, limit=_fmt_limit(opt, opt.maximum)))
    return value


def _fmt_limit(opt: Option, value: float) -> str:
    if opt.kind == SIZE:
        return _human_size(int(value))
    return f"{value:g}"


def _human_size(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB"):
        if size < 1024:
            return f"{size:.0f} {unit}"
        size /= 1024
    return f"{size:.0f} GiB"
