"""配置加载与热重载模块。

安全原则：所有敏感凭证字段均禁用 repr 输出，避免在日志或异常中被意外打印。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import dotenv_values

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = BASE_DIR / ".env"
DEFAULT_DEVICES_PATH = BASE_DIR / "devices.yaml"
DEFAULT_HOUSEHOLD_STATE_PATH = BASE_DIR / "household_state.json"
DEFAULT_VOICE_CACHE_DIR = BASE_DIR / ".voice_cache"
DEFAULT_ASR_MODEL_DIR = BASE_DIR / "asr_models" / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"


@dataclass(frozen=True)
class AppSettings:
    """运行环境配置（源自 .env）。"""

    ha_url: str
    ha_token: str = field(repr=False)
    feishu_app_id: str = field(repr=False)
    feishu_app_secret: str = field(repr=False)
    feishu_group_chat_id: str = ""
    feishu_poll_interval_seconds: float = 3.0
    feishu_webhook_url: str = field(default="", repr=False)
    devices_path: Path = DEFAULT_DEVICES_PATH
    household_state_path: Path = DEFAULT_HOUSEHOLD_STATE_PATH
    voice_cache_dir: Path = DEFAULT_VOICE_CACHE_DIR
    voice_retention_days: int = 7
    asr_model_dir: Path = DEFAULT_ASR_MODEL_DIR
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3.5:4b"
    ollama_enabled: bool = True
    ollama_timeout: float = 25.0
    request_timeout: float = 10.0
    geofence_cooldown_seconds: int = 30

    @property
    def has_ha_token(self) -> bool:
        return bool(self.ha_token.strip())

    @property
    def has_feishu_credentials(self) -> bool:
        return bool(self.feishu_app_id.strip() and self.feishu_app_secret.strip())


@dataclass(frozen=True)
class ModeConfig:
    """单个自动化模式的配置。"""

    name: str
    turn_on: tuple[str, ...] = ()
    turn_off: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    only_after_sunset: bool = False


@dataclass(frozen=True)
class DeviceCatalog:
    """设备别名映射、模式定义与家庭成员配置（源自 devices.yaml）。"""

    devices: dict[str, str]
    modes: dict[str, ModeConfig]
    members: tuple[str, ...] = ()
    router_trackers: dict[str, str] = field(default_factory=dict)
    router_offline_grace_seconds: int = 300
    lan_devices: dict[str, str] = field(default_factory=dict)
    lan_poll_interval_seconds: int = 60
    lan_offline_grace_seconds: int = 600
    warnings: tuple[str, ...] = ()

    def resolve_mode_name(self, raw_name: str) -> str | None:
        """支持通过模式英文键名或中文别名查找模式。"""
        key = raw_name.strip().lower()
        if not key:
            return None
        for mode_name, mode in self.modes.items():
            if mode_name.lower() == key:
                return mode_name
            for alias in mode.aliases:
                if alias.strip().lower() == key:
                    return mode_name
        return None


# 默认常用中文别名（即使 devices.yaml 中未显式写 aliases 也可识别）
DEFAULT_MODE_ALIASES: dict[str, tuple[str, ...]] = {
    "leave_home": ("离家", "离家模式", "出门", "外出", "离开", "leave"),
    "arrive_home": ("回家", "回家模式", "到家", "进入", "arrive", "home"),
}


def load_settings(env_path: Path = DEFAULT_ENV_PATH) -> AppSettings:
    """从本项目 .env 与专属环境变量加载运行配置（.env 优先，彻底忽略全局 FEISHU_* 变量）。"""
    file_env: dict[str, str] = {}
    if env_path.exists():
        raw_env = dotenv_values(dotenv_path=env_path)
        file_env = {k: (v or "").strip() for k, v in raw_env.items() if k}

    def get_val(key: str, default: str = "") -> str:
        # 优先使用本项目 .env 中的值，其次才读取同名进程环境变量
        if key in file_env and file_env[key] != "":
            return file_env[key]
        return os.getenv(key, default).strip()

    ha_url = get_val("HA_URL", "http://127.0.0.1:8123").rstrip("/")
    ha_token = get_val("HA_TOKEN", "")
    # 使用本项目专属变量名，彻底隔离全局 FEISHU_APP_ID / FEISHU_APP_SECRET
    feishu_app_id = get_val("REMOTE_LAMP_FEISHU_APP_ID", "")
    feishu_app_secret = get_val("REMOTE_LAMP_FEISHU_APP_SECRET", "")
    feishu_group_chat_id = get_val("REMOTE_LAMP_FEISHU_GROUP_CHAT_ID", "")
    feishu_poll_interval = float(get_val("REMOTE_LAMP_FEISHU_POLL_INTERVAL_SECONDS", "3"))
    feishu_webhook_url = get_val("REMOTE_LAMP_FEISHU_WEBHOOK_URL", "")
    devices_file = Path(get_val("DEVICES_YAML", str(DEFAULT_DEVICES_PATH)))
    if not devices_file.is_absolute():
        devices_file = (BASE_DIR / devices_file).resolve()

    state_file = Path(get_val("HOUSEHOLD_STATE_PATH", str(DEFAULT_HOUSEHOLD_STATE_PATH)))
    if not state_file.is_absolute():
        state_file = (BASE_DIR / state_file).resolve()

    voice_dir = Path(get_val("VOICE_CACHE_DIR", str(DEFAULT_VOICE_CACHE_DIR)))
    if not voice_dir.is_absolute():
        voice_dir = (BASE_DIR / voice_dir).resolve()

    asr_dir = Path(get_val("ASR_MODEL_DIR", str(DEFAULT_ASR_MODEL_DIR)))
    if not asr_dir.is_absolute():
        asr_dir = (BASE_DIR / asr_dir).resolve()

    voice_days = max(1, int(get_val("VOICE_RETENTION_DAYS", "7")))
    ollama_url = get_val("REMOTE_LAMP_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    ollama_model = get_val("REMOTE_LAMP_OLLAMA_MODEL", "qwen3.5:4b")
    ollama_enabled = get_val("REMOTE_LAMP_OLLAMA_ENABLED", "true").lower() not in ("0", "false", "no", "off")
    ollama_timeout = float(get_val("REMOTE_LAMP_OLLAMA_TIMEOUT", "25"))

    timeout = float(get_val("HA_REQUEST_TIMEOUT", "10"))
    cooldown = int(get_val("GEOFENCE_COOLDOWN_SECONDS", "30"))

    return AppSettings(
        ha_url=ha_url,
        ha_token=ha_token,
        feishu_app_id=feishu_app_id,
        feishu_app_secret=feishu_app_secret,
        feishu_group_chat_id=feishu_group_chat_id,
        feishu_poll_interval_seconds=feishu_poll_interval,
        feishu_webhook_url=feishu_webhook_url,
        devices_path=devices_file,
        household_state_path=state_file,
        voice_cache_dir=voice_dir,
        voice_retention_days=voice_days,
        asr_model_dir=asr_dir,
        ollama_url=ollama_url,
        ollama_model=ollama_model,
        ollama_enabled=ollama_enabled,
        ollama_timeout=ollama_timeout,
        request_timeout=timeout,
        geofence_cooldown_seconds=cooldown,
    )


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        return (value.strip(),) if value.strip() else ()
    return tuple(str(item).strip() for item in value if str(item).strip())


def load_device_catalog(devices_path: Path = DEFAULT_DEVICES_PATH) -> DeviceCatalog:
    """解析 devices.yaml 并校验模式中引用的设备名。"""
    if not devices_path.exists():
        raise FileNotFoundError(f"未找到设备配置文件: {devices_path}")

    raw = yaml.safe_load(devices_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("devices.yaml 顶层必须为字典结构")

    raw_devices = raw.get("devices") or {}
    devices: dict[str, str] = {}
    for name, entity_id in raw_devices.items():
        clean_name = str(name).strip()
        clean_eid = str(entity_id).strip()
        if clean_name and clean_eid:
            devices[clean_name] = clean_eid

    raw_modes = raw.get("modes") or {}
    modes: dict[str, ModeConfig] = {}
    warnings: list[str] = []

    for mode_name, mode_body in raw_modes.items():
        m_name = str(mode_name).strip()
        if not m_name or not isinstance(mode_body, dict):
            continue
        turn_on = _as_str_tuple(mode_body.get("turn_on"))
        turn_off = _as_str_tuple(mode_body.get("turn_off"))
        custom_aliases = _as_str_tuple(mode_body.get("aliases"))
        merged_aliases = tuple(
            dict.fromkeys((*DEFAULT_MODE_ALIASES.get(m_name, ()), *custom_aliases))
        )
        only_after_sunset = bool(mode_body.get("only_after_sunset", False))

        for target in (*turn_on, *turn_off):
            if target not in devices:
                warnings.append(f"模式 '{m_name}' 引用了未定义的设备 '{target}'")

        modes[m_name] = ModeConfig(
            name=m_name,
            turn_on=turn_on,
            turn_off=turn_off,
            aliases=merged_aliases,
            only_after_sunset=only_after_sunset,
        )

    raw_household = raw.get("household") or {}
    members = _as_str_tuple(raw_household.get("members")) if isinstance(raw_household, dict) else ()
    router_trackers: dict[str, str] = {}
    router_offline_grace = 300
    lan_devices: dict[str, str] = {}
    lan_poll_interval = 60
    lan_offline_grace = 600
    if isinstance(raw_household, dict):
        raw_trackers = raw_household.get("router_trackers") or {}
        if isinstance(raw_trackers, dict):
            for k, v in raw_trackers.items():
                mk = str(k).strip()
                mv = str(v or "").strip()
                if mk and mv:
                    router_trackers[mk] = mv
        router_offline_grace = max(60, int(raw_household.get("router_offline_grace_seconds", 300)))
        raw_lan = raw_household.get("lan_devices") or {}
        if isinstance(raw_lan, dict):
            for k, v in raw_lan.items():
                mk = str(k).strip()
                mv = str(v or "").strip()
                if mk and mv:
                    lan_devices[mk] = mv
        lan_poll_interval = max(15, int(raw_household.get("lan_poll_interval_seconds", 60)))
        lan_offline_grace = max(60, int(raw_household.get("lan_offline_grace_seconds", 600)))

    return DeviceCatalog(
        devices=devices,
        modes=modes,
        members=members,
        router_trackers=router_trackers,
        router_offline_grace_seconds=router_offline_grace,
        lan_devices=lan_devices,
        lan_poll_interval_seconds=lan_poll_interval,
        lan_offline_grace_seconds=lan_offline_grace,
        warnings=tuple(warnings),
    )


class HotReloadCatalog:
    """基于文件 mtime 的轻量级热重载容器，修改 devices.yaml 无需重启服务。"""

    def __init__(self, devices_path: Path = DEFAULT_DEVICES_PATH) -> None:
        self._path = devices_path
        self._mtime_ns: int = -1
        self._catalog: DeviceCatalog | None = None

    def get(self) -> DeviceCatalog:
        stat = self._path.stat()
        if self._catalog is None or stat.st_mtime_ns != self._mtime_ns:
            self._catalog = load_device_catalog(self._path)
            self._mtime_ns = stat.st_mtime_ns
        return self._catalog
