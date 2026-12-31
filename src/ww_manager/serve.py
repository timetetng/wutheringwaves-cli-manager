"""ww serve --stdio：面向图形客户端的 NDJSON 协议服务。

标准输入接收请求行，标准输出只输出 JSON：请求响应、ready 事件、日志事件与进度事件。
写操作串行执行，只读请求并行执行；请求中的 game_path 优先于服务启动时的默认游戏目录。
错误响应的 code 是稳定机器标识，message 只作诊断文本；界面文案由客户端按 code 映射。
"""

import concurrent.futures
import json
import logging
import sys
import threading
import time
from functools import partial
from importlib import metadata
from pathlib import Path
from typing import IO, Any, Dict, List, Optional, Tuple

from ww_manager.base import settings
from ww_manager.base.appconfig import CONFIG_FILE, load_app_config
from ww_manager.base.disk_usage import directory_usage, free_bytes
from ww_manager.base.download import cancel_all_download_sessions
from ww_manager.base.errors import CodedError, ConfigError, DiskSpaceError, IncrementalError, NetworkError, WWError
from ww_manager.base.i18n import t
from ww_manager.base.paths import TOOL_DIR
from ww_manager.base.paths import game_path as resolve_game_path
from ww_manager.base.versions import newer_version
from ww_manager.commands import clean as clean_commands
from ww_manager.commands import incremental_reminder, update_reminder
from ww_manager.commands import log as log_commands
from ww_manager.commands import runtime as runtime_commands
from ww_manager.commands import update as update_commands
from ww_manager.commands.checkout import CACHE_MODES, resolve_checkout_cache_mode
from ww_manager.config import APPID_TO_SERVER, SERVER_NAMES
from ww_manager.core import WGameManager
from ww_manager.game.launcher import detect_server, parse_launcher_config
from ww_manager.game.local_state import detect_local_state
from ww_manager.ui.console import console as shared_console
from ww_manager.ui.progress import set_progress_sink

__version__ = metadata.version("ww-manager")

PROTOCOL_VERSION = 1
PROGRESS_THROTTLE_SECONDS = 0.1

WRITE_METHODS = {"download", "sync", "checkout", "predownload", "incremental", "update", "launch", "setup_linux"}


class ProtocolError(Exception):
    """协议层错误：code 是稳定机器标识，message 是诊断文本，界面文案按 code 映射。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _ProtocolLogHandler(logging.Handler):
    """把日志记录转成 NDJSON log 事件，不向终端输出。"""

    def __init__(self, server: "ProtocolServer") -> None:
        super().__init__()
        self.server = server
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except (TypeError, ValueError):
            self.handleError(record)
            return
        try:
            self.server.send_event(
                {
                    "event": "log",
                    "level": record.levelname.lower(),
                    "message": message,
                }
            )
        except (OSError, ValueError):
            self.handleError(record)


def _usage_payload(usage: Any) -> Dict[str, int]:
    return {
        "files": int(usage.files),
        "logical": int(usage.logical),
        "exclusive": int(usage.exclusive),
        "shared": int(usage.shared),
    }


class ProtocolServer:
    """处理一个常驻 stdio 会话：读请求、并行只读/串行写、写响应与事件。"""

    def __init__(
        self,
        default_game_path: Optional[Path],
        output: IO[str],
    ) -> None:
        self.default_game_path = default_game_path
        self.output = output
        self._write_lock = threading.Lock()
        self._active_mutation_id: Any = None
        self._active_lock = threading.Lock()
        self._local = threading.local()
        self._progress_last: Dict[int, float] = {}
        self._progress_lock = threading.Lock()
        self._read_executor = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="ww-read")
        self._write_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ww-write")

    def send_event(self, event: Dict[str, Any]) -> None:
        event = dict(event)
        event.setdefault("id", self._event_request_id())
        self._write(event)

    def _event_request_id(self) -> Any:
        request_id = getattr(self._local, "request_id", None)
        if request_id is not None:
            return request_id
        with self._active_lock:
            return self._active_mutation_id

    def _write(self, payload: Dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            self.output.write(line + "\n")
            self.output.flush()

    def _progress_sink(self, event: Dict[str, Any]) -> None:
        state = event.get("state")
        task_id = int(event.get("task_id", 0))
        now = time.monotonic()
        with self._progress_lock:
            last = self._progress_last.get(task_id)
            total = event.get("total")
            completed = event.get("completed") or 0.0
            finished = isinstance(total, (int, float)) and total > 0 and completed >= total
            throttle = (
                state == "updated" and last is not None and now - last < PROGRESS_THROTTLE_SECONDS and not finished
            )
            if throttle:
                return
            self._progress_last[task_id] = now
            if state == "removed":
                self._progress_last.pop(task_id, None)
        self.send_event(event)

    def serve(self, stream: IO[str]) -> None:
        self._write({"event": "ready", "protocol": PROTOCOL_VERSION, "version": __version__})
        try:
            for raw in stream:
                line = raw.strip()
                if not line:
                    continue
                self._handle_line(line)
        finally:
            self._read_executor.shutdown(wait=True)
            self._write_executor.shutdown(wait=True)

    def _handle_line(self, line: str) -> None:
        try:
            payload = json.loads(line)
        except ValueError as e:
            self._write(
                {
                    "id": None,
                    "ok": False,
                    "error": {"code": "invalid_json", "message": f"invalid JSON: {e}"},
                }
            )
            return
        if not isinstance(payload, dict):
            self._write(
                {
                    "id": None,
                    "ok": False,
                    "error": {"code": "invalid_request", "message": "request must be a JSON object"},
                }
            )
            return
        request_id = payload.get("id")
        if isinstance(request_id, bool) or not isinstance(request_id, (int, str)) or request_id == "":
            self._write(
                {
                    "id": None,
                    "ok": False,
                    "error": {"code": "invalid_request", "message": "id must be a non-empty string or integer"},
                }
            )
            return
        method = payload.get("method")
        if not isinstance(method, str) or not method:
            self._write(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {"code": "invalid_request", "message": "method must be a non-empty string"},
                }
            )
            return
        params = payload.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            self._write(
                {
                    "id": request_id,
                    "ok": False,
                    "error": {"code": "invalid_params", "message": "params must be a JSON object"},
                }
            )
            return
        mutation = self._is_mutation(method, params)
        executor = self._write_executor if mutation else self._read_executor
        future = executor.submit(self._execute, request_id, method, params, mutation)
        future.add_done_callback(partial(self._future_done, request_id))

    def _future_done(self, request_id: Any, future: "concurrent.futures.Future[None]") -> None:
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            self._write({"id": request_id, "ok": False, "error": {"code": "internal_error", "message": str(exc)}})

    def _is_mutation(self, method: str, params: Dict[str, Any]) -> bool:
        if method in WRITE_METHODS:
            return True
        if method == "config":
            return ("value" in params and params.get("value") is not None) or params.get("unset") is True
        if method == "resource":
            action = params.get("action")
            return isinstance(action, str) and action in {"install", "remove", "use"}
        if method == "clean":
            return params.get("action") == "delete"
        return False

    def _execute(self, request_id: Any, method: str, params: Dict[str, Any], mutation: bool) -> None:
        self._local.request_id = request_id
        if mutation:
            with self._active_lock:
                self._active_mutation_id = request_id
        try:
            result = self._dispatch(method, params)
        except ProtocolError as e:
            self._write({"id": request_id, "ok": False, "error": {"code": e.code, "message": e.message}})
        except CodedError as e:
            self._write({"id": request_id, "ok": False, "error": {"code": e.code, "message": e.message}})
        except ConfigError as e:
            self._write({"id": request_id, "ok": False, "error": {"code": "config_error", "message": str(e)}})
        except NetworkError as e:
            self._write({"id": request_id, "ok": False, "error": {"code": "network_error", "message": str(e)}})
        except DiskSpaceError as e:
            self._write({"id": request_id, "ok": False, "error": {"code": "disk_space", "message": str(e)}})
        except IncrementalError as e:
            self._write({"id": request_id, "ok": False, "error": {"code": "incremental_error", "message": str(e)}})
        except WWError as e:
            self._write({"id": request_id, "ok": False, "error": {"code": "failed", "message": str(e)}})
        except KeyboardInterrupt:
            self._write(
                {"id": request_id, "ok": False, "error": {"code": "cancelled", "message": "operation cancelled"}}
            )
        except OSError as e:
            self._write({"id": request_id, "ok": False, "error": {"code": "os_error", "message": str(e)}})
        except ValueError as e:
            self._write({"id": request_id, "ok": False, "error": {"code": "invalid_params", "message": str(e)}})
        else:
            self._write({"id": request_id, "ok": True, "result": result})
        finally:
            self._local.request_id = None
            if mutation:
                with self._active_lock:
                    if self._active_mutation_id == request_id:
                        self._active_mutation_id = None

    def _dispatch(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        handlers = {
            "ping": self._handle_ping,
            "cancel": self._handle_cancel,
            "status": self._handle_status,
            "check_updates": self._handle_check_updates,
            "config": self._handle_config,
            "sync": self._handle_sync,
            "download": self._handle_download,
            "resource": self._handle_resource,
            "checkout": self._handle_checkout,
            "predownload": self._handle_predownload,
            "incremental": self._handle_predownload,
            "clean": self._handle_clean,
            "update": self._handle_update,
            "log": self._handle_log,
            "launch": self._handle_launch,
            "setup_linux": self._handle_setup_linux,
        }
        handler = handlers.get(method)
        if handler is None:
            raise ProtocolError("method_not_found", f"unknown method: {method}")
        return handler(params)

    # --- 参数与游戏路径 ---

    @staticmethod
    def _bool_param(params: Dict[str, Any], key: str, default: bool = False) -> bool:
        value = params.get(key, default)
        if value is None:
            return default
        if not isinstance(value, bool):
            raise ProtocolError("invalid_params", f"{key} must be a boolean")
        return value

    @staticmethod
    def _str_param(params: Dict[str, Any], key: str, *, required: bool = False) -> Optional[str]:
        value = params.get(key)
        if value is None:
            if required:
                raise ProtocolError("invalid_params", f"{key} is required")
            return None
        if not isinstance(value, str) or not value.strip():
            raise ProtocolError("invalid_params", f"{key} must be a non-empty string")
        return value.strip()

    def _game_path(self, params: Dict[str, Any], *, must_exist: bool = True) -> Path:
        raw = params.get("game_path")
        if raw is None:
            path = self.default_game_path
        elif isinstance(raw, str) and raw.strip():
            path = Path(raw).expanduser()
        else:
            raise ProtocolError("invalid_params", "game_path must be a non-empty string")
        if path is None:
            raise ProtocolError("game_path_missing", "game_path is not set; pass game_path or start with --path")
        path = Path(path).expanduser().resolve(strict=False)
        if must_exist and not path.exists():
            raise ProtocolError("path_not_found", f"game path does not exist: {path}")
        return path

    @staticmethod
    def _manager(path: Path, server: str) -> WGameManager:
        if server not in SERVER_NAMES:
            raise ProtocolError("invalid_params", f"unknown server: {server}")
        return WGameManager(path, server)

    # --- 只读命令 ---

    def _handle_ping(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {"protocol": PROTOCOL_VERSION, "version": __version__}

    def _handle_cancel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        with self._active_lock:
            active_id = self._active_mutation_id
        if active_id is None:
            return {"cancelled": False}
        cancel_all_download_sessions()
        return {"cancelled": True, "request_id": active_id}

    def _handle_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        path = self._game_path(params)
        launcher = parse_launcher_config(path)
        detected = detect_local_state(path)
        app_id = str(launcher.get("appId", ""))
        server = detected.server or APPID_TO_SERVER.get(app_id) or "cn"
        manager = WGameManager(path, server)
        state = manager._read_resource_state()
        game_version = self._extract_game_version(launcher, detected)
        raw_latest = load_app_config().get("latest_available_version")
        latest = raw_latest if isinstance(raw_latest, str) and raw_latest else None
        available = newer_version(__version__, latest)
        free = free_bytes(path)
        _files, _logical, cache_bytes = directory_usage(resolve_game_path(path, TOOL_DIR))
        hint = incremental_reminder.load_schedule_hint(path, server)
        schedule = dict(incremental_reminder.schedule_hint_fields(hint))
        return {
            "game_dir": str(path),
            "server": server,
            "game_version": game_version,
            "active_tier": state.get("active_tier"),
            "incomplete": list(state.get("incomplete", [])),
            "tool_version": __version__,
            "latest_tool_version": latest,
            "update_available": available is not None,
            "disk_free_bytes": free,
            "cache_bytes": cache_bytes,
            "schedule": schedule,
        }

    @staticmethod
    def _extract_game_version(launcher: Dict[str, Any], detected: Any) -> Optional[str]:
        game_version = detected.version or launcher.get("version")
        if not isinstance(game_version, str) or not game_version:
            return None
        return game_version

    @classmethod
    def _local_game_version(cls, path: Path) -> Optional[str]:
        return cls._extract_game_version(parse_launcher_config(path), detect_local_state(path))

    def _config_item(self, option: settings.Option, value: Any, source: str) -> Dict[str, Any]:
        return {"key": option.key, "value": value, "source": source, "description": t(option.description)}

    def _config_payload(self, rows: List[Tuple[settings.Option, Any, str]]) -> Dict[str, Any]:
        return {
            "config_file": str(CONFIG_FILE),
            "items": [self._config_item(option, value, source) for option, value, source in rows],
        }

    def _handle_check_updates(self, params: Dict[str, Any]) -> Dict[str, Any]:
        latest_tool = update_reminder.refresh_latest_version(__version__)
        tool_available = newer_version(__version__, latest_tool) is not None
        game: Dict[str, Any] = {
            "available": False,
            "target_version": None,
            "predownload": False,
            "cached": False,
            "release_kind": incremental_reminder.RELEASE_KIND_UNKNOWN,
            "apply_policy": incremental_reminder.APPLY_POLICY_NONE,
            "maintenance_start": None,
            "maintenance_end": None,
        }
        try:
            path = self._game_path(params, must_exist=False)
        except ProtocolError:
            path = None
        if path is not None and path.is_dir():
            try:
                server = detect_server(path)
            except WWError:
                server = None
            game = incremental_reminder.check_game_update(path, server)
        latest_game = game.get("target_version")
        if not game.get("available") and not latest_game and path is not None and path.is_dir():
            latest_game = self._local_game_version(path)
        return {
            "tool_version": __version__,
            "latest_tool_version": latest_tool,
            "update_available": tool_available,
            "game_update_available": bool(game.get("available")),
            "game_latest_version": latest_game,
            "game_update_predownload": bool(game.get("predownload")),
            "game_update_cached": bool(game.get("cached")),
            "game_update_release_kind": game.get("release_kind") or incremental_reminder.RELEASE_KIND_UNKNOWN,
            "game_update_apply_policy": game.get("apply_policy") or incremental_reminder.APPLY_POLICY_NONE,
            "maintenance_start": game.get("maintenance_start"),
            "maintenance_end": game.get("maintenance_end"),
        }

    def _handle_config(self, params: Dict[str, Any]) -> Dict[str, Any]:
        key = self._str_param(params, "key")
        value = params.get("value")
        unset = self._bool_param(params, "unset")
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise ProtocolError("invalid_params", "value must be a string, number, or boolean")
        if key is None:
            if value is not None or unset:
                raise ProtocolError("invalid_params", "key is required when writing or unsetting a value")
            return self._config_payload(settings.rows())
        option = settings.option(key)
        if unset:
            settings.unset_value(key)
            payload = self._config_payload([(option, settings.get(key), settings.source(key))])
            payload["changed"] = True
            return payload
        if value is None:
            return self._config_payload([(option, settings.get(key), settings.source(key))])
        settings.set_value(key, value)
        payload = self._config_payload([(option, settings.get(key), settings.source(key))])
        payload["changed"] = True
        return payload

    def _handle_resource(self, params: Dict[str, Any]) -> Dict[str, Any]:
        action = params.get("action", "list")
        if not isinstance(action, str) or action not in {"list", "install", "remove", "use"}:
            raise ProtocolError("invalid_params", "action must be one of: list, install, remove, use")
        path = self._game_path(params)
        if action == "list":
            server = detect_server(path)
            manager = self._manager(path, server)
            return {"tiers": manager.resource_tier_status()}
        tier = self._str_param(params, "tier", required=True)
        assert tier is not None
        tier = tier.lower()
        server = detect_server(path)
        manager = self._manager(path, server)
        if action == "use":
            manager.use_resource_tier(tier)
            return {"tier": tier, "active": True}
        if action == "install":
            config_url = self._str_param(params, "config_url")
            force_md5 = self._bool_param(params, "force_md5")
            force = self._bool_param(params, "force")
            manager.download_resource_tier(tier, config_url=config_url, force_check_md5=force_md5, force_space=force)
            installed_state: Optional[Dict[str, Any]] = None
            for item in manager.resource_tier_status():
                if item["tier"] == tier:
                    installed_state = item
                    break
            return {"tier": tier, "installed": True, "state": installed_state}
        if not self._bool_param(params, "confirmed"):
            raise ProtocolError("confirmation_required", "resource removal requires confirmed=true")
        manager.remove_resource_tier(tier)
        return {"tier": tier, "removed": True}

    def _handle_log(self, params: Dict[str, Any]) -> Dict[str, Any]:
        path = self._game_path(params)
        log_file = log_commands.client_log_path(path)
        if not log_file.exists():
            return {"found": False, "url": None, "reason": "log_missing"}
        url = log_commands.gacha_url(log_file)
        if not url:
            return {"found": False, "url": None, "reason": "url_not_found"}
        return {"found": True, "url": url, "reason": None}

    def _handle_launch(self, params: Dict[str, Any]) -> Dict[str, Any]:
        path = self._game_path(params)
        return runtime_commands.launch_game(path)

    def _handle_setup_linux(self, params: Dict[str, Any]) -> Dict[str, Any]:
        action = params.get("action", "check")
        if not isinstance(action, str) or action not in {"check", "run"}:
            raise ProtocolError("invalid_params", "action must be one of: check, run")
        if action == "check":
            raw = params.get("game_path")
            if raw is None:
                resolved = self.default_game_path
            elif isinstance(raw, str) and raw.strip():
                resolved = Path(raw).expanduser().resolve(strict=False)
            else:
                raise ProtocolError("invalid_params", "game_path must be a non-empty string")
            return runtime_commands.setup_linux_status(
                Path(resolved).expanduser().resolve(strict=False) if resolved is not None else None
            )
        path = self._game_path(params)
        return runtime_commands.run_setup_linux(
            path,
            yes=self._bool_param(params, "yes"),
            no_install=self._bool_param(params, "no_install"),
            check_only=self._bool_param(params, "check_only"),
            rebuild=self._bool_param(params, "rebuild"),
            proton=self._str_param(params, "proton"),
            on_log=lambda line: self.send_event({"event": "log", "level": "info", "message": line}),
        )

    # --- 写命令 ---

    def _handle_sync(self, params: Dict[str, Any]) -> Dict[str, Any]:
        path = self._game_path(params)
        force = self._bool_param(params, "force")
        new = self._bool_param(params, "new")
        recheck = self._bool_param(params, "recheck")
        manager = self._manager(path, detect_server(path))
        if new:
            if not manager.verify_new_version(force_space=force):
                raise ProtocolError("verify_failed", "verification found problems")
        else:
            manager.sync_files(force_check_md5=recheck, force_space=force)
        manager.remind_resource_tiers()
        return {"success": True}

    def _handle_download(self, params: Dict[str, Any]) -> Dict[str, Any]:
        path = self._game_path(params, must_exist=False)
        server = self._str_param(params, "server", required=True)
        assert server is not None
        tier = (self._str_param(params, "tier") or "hd").lower()
        force = self._bool_param(params, "force")
        manager = self._manager(path, server)
        manager.download_full(tier=tier, force_space=force)
        manager.remind_resource_tiers()
        return {"server": server, "tier": tier, "success": True}

    def _handle_checkout(self, params: Dict[str, Any]) -> Dict[str, Any]:
        path = self._game_path(params)
        server = self._str_param(params, "server", required=True)
        assert server is not None
        force_sync = self._bool_param(params, "force_sync")
        force = self._bool_param(params, "force")
        cache_mode = self._str_param(params, "cache_mode")
        if cache_mode is not None and cache_mode not in CACHE_MODES:
            raise ProtocolError("invalid_params", f"cache_mode must be one of: {', '.join(CACHE_MODES)}")
        manager = self._manager(path, server)
        resolved = resolve_checkout_cache_mode(
            manager,
            server,
            cache_mode,
            ask=lambda: None,
            interactive=False,
        )
        if resolved is None:
            raise ProtocolError("cancelled", "checkout cache mode selection was cancelled")
        manager.checkout(server, force_sync=force_sync, force_space=force, cache_mode=resolved)
        manager.report_checkout_cache_usage()
        manager.remind_resource_tiers()
        files, logical, exclusive = manager.checkout_cache_usage()
        return {
            "server": server,
            "cache_mode": resolved,
            "cache_usage": {"files": files, "logical": logical, "exclusive": exclusive},
            "success": True,
        }

    def _handle_predownload(self, params: Dict[str, Any]) -> Dict[str, Any]:
        action = params.get("action", "download")
        if not isinstance(action, str) or action not in {"download", "apply"}:
            raise ProtocolError("invalid_params", "action must be one of: download, apply")
        path = self._game_path(params)
        force = self._bool_param(params, "force")
        config_url = self._str_param(params, "config_url")
        server = detect_server(path)
        manager = self._manager(path, server)
        logger = logging.getLogger("WW_Manager")
        hint = incremental_reminder.load_schedule_hint(path, server)
        for line in incremental_reminder.schedule_hint_lines(hint):
            logger.info(line)
        if hint is not None:
            if action == "apply" and hint.maintenance_start > time.time():
                logger.warning(
                    t(
                        "维护尚未开始，预计 {time} 开始；请确认后再应用。",
                        time=incremental_reminder.schedule_time_text(hint.maintenance_start),
                    )
                )
            elif action == "download" and hint.predownload_at is not None and time.time() < hint.predownload_at:
                logger.warning(
                    t(
                        "预下载尚未开启，预计 {time} 开放。",
                        time=incremental_reminder.schedule_time_text(hint.predownload_at),
                    )
                )
        if action == "apply":
            if not self._bool_param(params, "confirmed"):
                raise ProtocolError("confirmation_required", "applying incremental updates requires confirmed=true")
            success = manager.apply_incremental(force_space=force)
            if not success:
                raise ProtocolError("incremental_failed", "failed to apply incremental update")
            return {"success": True, "action": action}
        success = manager.download_incremental(config_url=config_url, force_space=force)
        if not success:
            raise ProtocolError("incremental_failed", "failed to download incremental packages")
        return {"success": True, "action": action}

    def _clean_context(self, path: Path) -> Tuple[WGameManager, List[str], Optional[str]]:
        active_server = detect_server(path, None)
        manager = self._manager(path, detect_server(path))
        tiers = [row["tier"] for row in manager.resource_tier_status() if row["present"] or row["version"]]
        return manager, tiers, active_server

    @staticmethod
    def _clean_blocked(target: Any, usage: Any) -> Optional[str]:
        if target.active:
            return "active_server"
        if usage.empty:
            return "empty"
        return None

    def _clean_categories(self, path: Path) -> List[Dict[str, Any]]:
        _manager, tiers, active_server = self._clean_context(path)
        categories: List[Dict[str, Any]] = []
        for category in clean_commands.CATEGORY_ORDER:
            targets = []
            for target in clean_commands.category_targets(path, category, tiers, active_server):
                usage = clean_commands.target_usage(target)
                blocked = self._clean_blocked(target, usage)
                targets.append(
                    {
                        "key": target.key,
                        "label": target.label,
                        "cleanup": target.cleanup,
                        "tier": target.tier,
                        "server": target.server,
                        "active": target.active,
                        "empty": usage.empty,
                        "detail": clean_commands.describe_target(target, usage),
                        "usage": _usage_payload(usage),
                        "blocked": blocked,
                    }
                )
            categories.append(
                {
                    "key": category,
                    "label": clean_commands.category_label(category),
                    "description": clean_commands.category_description(category),
                    "targets": targets,
                }
            )
        return categories

    def _handle_clean(self, params: Dict[str, Any]) -> Dict[str, Any]:
        action = params.get("action", "list")
        if not isinstance(action, str) or action not in {"list", "delete"}:
            raise ProtocolError("invalid_params", "action must be one of: list, delete")
        path = self._game_path(params)
        if action == "list":
            return {"categories": self._clean_categories(path)}
        key = self._str_param(params, "key", required=True)
        assert key is not None
        manager, tiers, active_server = self._clean_context(path)
        found = None
        for category in clean_commands.CATEGORY_ORDER:
            for target in clean_commands.category_targets(path, category, tiers, active_server):
                if target.key == key:
                    found = target
                    break
            if found is not None:
                break
        if found is None:
            raise ProtocolError("not_found", f"cleanup target not found: {key}")
        usage_before = clean_commands.target_usage(found)
        blocked = self._clean_blocked(found, usage_before)
        if blocked is not None:
            raise ProtocolError("target_blocked", f"cleanup target is blocked: {blocked}")
        if not self._bool_param(params, "confirmed"):
            raise ProtocolError("confirmation_required", "cleanup deletion requires confirmed=true")
        if found.cleanup == clean_commands.CLEANUP_UNINSTALL:
            confirm_server = self._str_param(params, "confirm_server")
            if confirm_server != found.server:
                raise ProtocolError(
                    "confirmation_required", "uninstall requires confirm_server equal to the server name"
                )
        if found.cleanup == clean_commands.CLEANUP_TIER and found.tier:
            manager.remove_resource_tier(found.tier)
            return {"key": key, "removed": True, "usage_before": _usage_payload(usage_before)}
        freed = clean_commands.remove_target(path, found)
        return {
            "key": key,
            "removed": True,
            "usage_before": _usage_payload(usage_before),
            "freed": _usage_payload(freed),
        }

    def _handle_update(self, params: Dict[str, Any]) -> Dict[str, Any]:
        logger = logging.getLogger("WW_Manager")
        logger.info(t("开始检测更新环境..."))
        repo = update_commands.find_source_repo()
        if repo is not None:
            logger.info(t("检测到源码仓库: {repo}", repo=repo))
            logger.info(t("正在拉取最新代码并重新安装..."))
            success = update_commands.update_source(repo)
            logger.info(t("源码更新成功！") if success else t("源码更新失败，详见日志"))
            return {"method": "source", "success": success, "repo": str(repo)}
        if update_commands.installed_by_aur():
            logger.info(t("检测到通过 AUR 安装，尝试刷新索引并更新..."))
            result = update_commands.update_aur()
            if result is None:
                logger.warning(t("未找到 yay，请手动执行 {cmd} 更新。", cmd=update_commands.AUR_MANUAL_UPDATE_COMMAND))
                return {"method": "aur", "success": False, "reason": "yay_missing"}
            if result:
                logger.info(t("AUR 更新指令执行完成。"))
            return {"method": "aur", "success": result}
        logger.info(t("正在通过 uv 检查更新..."))
        uv_result = update_commands.update_uv_tool()
        if uv_result is None:
            logger.warning(t("无法识别安装环境，请手动执行更新。"))
            return {"method": "unknown", "success": False, "reason": "environment_unrecognized"}
        if uv_result:
            logger.info(t("uv 更新指令已执行。"))
        else:
            logger.warning(t("uv 更新失败。\n请手动执行 {cmd}", cmd=update_commands.UV_MANUAL_UPDATE_COMMAND))
        return {"method": "uv", "success": uv_result}


def run_serve(
    default_game_path: Optional[Path],
    input_stream: Optional[IO[str]] = None,
    output_stream: Optional[IO[str]] = None,
) -> int:
    """运行常驻协议服务直到输入流关闭。"""
    stream = input_stream if input_stream is not None else sys.stdin
    output = output_stream if output_stream is not None else sys.stdout
    server = ProtocolServer(default_game_path, output)

    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    log_handler = _ProtocolLogHandler(server)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    root.addHandler(log_handler)
    old_quiet = shared_console.quiet
    old_file = shared_console.file
    shared_console.quiet = True
    shared_console.file = sys.stderr
    set_progress_sink(server._progress_sink)
    if server.default_game_path is None:
        default_path = settings.get("default_path")
        if default_path:
            server.default_game_path = Path(default_path).expanduser()
    try:
        server.serve(stream)
    finally:
        set_progress_sink(None)
        shared_console.quiet = old_quiet
        shared_console.file = old_file
        root.removeHandler(log_handler)
        for handler in old_handlers:
            root.addHandler(handler)
        root.setLevel(old_level)
    return 0
