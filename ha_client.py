"""Home Assistant REST API 控制客户端。"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Literal

import requests

from config import AppSettings, DeviceCatalog

logger = logging.getLogger("remote_lamp.ha")

ActionType = Literal["on", "off", "toggle", "set"]

HVAC_MODE_LABELS: dict[str, str] = {
    "heat": "制热",
    "cool": "制冷",
    "dry": "除湿",
    "fan_only": "送风",
    "auto": "自动",
    "off": "关闭",
}

VALID_HVAC_MODES: frozenset[str] = frozenset({"heat", "cool", "dry", "fan_only"})
VALID_FAN_MODES: frozenset[str] = frozenset({"低风", "中风", "高风", "自动"})
VALID_LIGHT_EFFECTS: frozenset[str] = frozenset({"Auto", "阅读", "月光", "电视", "温馨", "冬暖", "夏凉"})
# 脉冲/点动型开关名单（仅电梯）：按一次自动回弹，不走布尔稳态回读校验与重复补发
PULSE_DEVICES: frozenset[str] = frozenset({"电梯"})

STATE_LABELS: dict[str, str] = {
    "on": "开启",
    "off": "关闭",
    "unavailable": "离线/不可用",
    "unknown": "未知",
    "cool": "制冷",
    "heat": "制热",
    "auto": "自动",
    "dry": "除湿",
    "fan_only": "送风",
}


@dataclass(frozen=True)
class DeviceCommand:
    """高自由度设备控制指令（支持开关、空调温度/模式/风速、灯光亮度/色温/情景模式）。"""

    device_name: str
    action: ActionType  # "on" | "off" | "toggle" | "set"
    hvac_mode: str | None = None
    temperature: int | None = None
    temp_delta: int | None = None
    fan_mode: str | None = None
    brightness_pct: int | None = None
    brightness_delta: int | None = None
    color_temp_kelvin: int | None = None
    effect: str | None = None

    def has_params(self) -> bool:
        return any(
            v is not None
            for v in (
                self.hvac_mode,
                self.temperature,
                self.temp_delta,
                self.fan_mode,
                self.brightness_pct,
                self.brightness_delta,
                self.color_temp_kelvin,
                self.effect,
            )
        )

    def describe_action(self) -> str:
        parts: list[str] = []
        if self.hvac_mode:
            parts.append(HVAC_MODE_LABELS.get(self.hvac_mode, self.hvac_mode))
        if self.temperature is not None:
            parts.append(f"{self.temperature}°C")
        elif self.temp_delta is not None:
            sign = "+" if self.temp_delta > 0 else ""
            parts.append(f"温度{sign}{self.temp_delta}°C")
        if self.fan_mode:
            parts.append(self.fan_mode)
        if self.effect:
            parts.append(f"{self.effect}模式")
        if self.brightness_pct is not None:
            parts.append(f"亮度{self.brightness_pct}%")
        elif self.brightness_delta is not None:
            parts.append("调亮" if self.brightness_delta > 0 else "调暗")
        if self.color_temp_kelvin is not None:
            parts.append(f"色温{self.color_temp_kelvin}K")
        if parts:
            prefix = "开启并设置" if self.action == "on" else "调节"
            return f"{prefix}（{' · '.join(parts)}）"
        return {"on": "打开", "off": "关闭", "toggle": "切换", "set": "调节"}.get(self.action, self.action)


@dataclass(frozen=True)
class ActionResult:
    device_name: str
    entity_id: str
    action: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class ModeExecutionResult:
    mode_name: str
    dry_run: bool
    results: tuple[ActionResult, ...]
    notes: tuple[str, ...] = ()

    @property
    def all_ok(self) -> bool:
        return all(item.ok for item in self.results)

    def format_summary(self) -> str:
        prefix = "[演练] " if self.dry_run else ""
        lines = [f"{prefix}模式 `{self.mode_name}` 执行完成："]
        if not self.results:
            lines.append("- 未触发任何设备动作")
        failed_names: list[str] = []
        for r in self.results:
            icon = "✅" if r.ok else "❌"
            if not r.ok:
                failed_names.append(r.device_name)
            act = {"on": "打开", "off": "关闭", "toggle": "切换"}.get(r.action, r.action)
            lines.append(f"- {icon} {act} {r.device_name}（{r.detail}）")
        for note in self.notes:
            lines.append(f"ℹ️ {note}")
        if failed_names:
            lines.append(f"⚠️ 告警：有 {len(failed_names)} 个设备未确认执行成功（{'、'.join(failed_names)}），请检查或手动处理！")
        return "\n".join(lines)


class HomeAssistantClient:
    """封装 Home Assistant 本地 HTTP API，绝不在日志或异常中暴露 Token。"""

    def __init__(self, settings: AppSettings) -> None:
        self._base_url = settings.ha_url
        self._timeout = settings.request_timeout
        self._has_token = settings.has_ha_token
        self._reload_lock = threading.Lock()
        self._last_reload_ts: dict[str, float] = {}
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Content-Type": "application/json",
            }
        )
        if settings.has_ha_token:
            self._session.headers["Authorization"] = f"Bearer {settings.ha_token}"

    def _require_token(self) -> None:
        if not self._has_token:
            raise RuntimeError("未配置 HA_TOKEN，请先在 .env 中填入 Home Assistant 长期访问令牌。")

    def check_connection(self) -> tuple[bool, str]:
        """验证 Home Assistant 连通性与令牌有效性（返回脱敏状态）。"""
        if not self._has_token:
            return False, "HA_TOKEN 未配置"
        try:
            resp = self._session.get(f"{self._base_url}/api/", timeout=self._timeout)
        except requests.RequestException as exc:
            return False, f"网络请求失败: {type(exc).__name__}"

        if resp.status_code == 200:
            msg = ""
            try:
                msg = resp.json().get("message", "OK")
            except ValueError:
                msg = "OK"
            return True, f"HTTP 200 ({msg})"
        if resp.status_code == 401:
            return False, "HTTP 401 (令牌无效或已过期)"
        return False, f"HTTP {resp.status_code}"

    def get_states_map(self) -> dict[str, dict]:
        """一次性拉取 Home Assistant 中全部实体状态并转为 {entity_id: state_obj}。"""
        self._require_token()
        resp = self._session.get(f"{self._base_url}/api/states", timeout=self._timeout)
        resp.raise_for_status()
        items = resp.json()
        return {item["entity_id"]: item for item in items if isinstance(item, dict) and "entity_id" in item}

    def get_router_tracker_states(
        self,
        router_trackers: dict[str, str],
        target_members: list[str] | None = None,
    ) -> dict[str, bool | None]:
        """从 Home Assistant 读取华为路由器 device_tracker 真实 Wi-Fi 关联状态。

        返回值：
        - True: 路由器明确报告 home（手机真实连在子母路由 Wi-Fi 上，即使息屏休眠也是 True）
        - False: 路由器明确报告 not_home（手机已真实断开路由器 Wi-Fi）
        - None: unavailable / unknown / missing（路由器重启或集成重载中，绝不误判离家）
        """
        if not router_trackers:
            return {}
        names = target_members if target_members is not None else list(router_trackers.keys())
        needed = {m: router_trackers[m] for m in names if router_trackers.get(m)}
        if not needed:
            return {}
        states = self.get_states_map()
        results: dict[str, bool | None] = {}
        for member, entity_id in needed.items():
            raw = str((states.get(entity_id) or {}).get("state", "missing")).strip().lower()
            if raw == "home":
                results[member] = True
            elif raw == "not_home":
                results[member] = False
            else:
                results[member] = None
        return results

    def get_device_statuses(self, catalog: DeviceCatalog) -> list[dict[str, str]]:
        """获取 devices.yaml 中所有已配置设备的实时状态（含空调温度/风速与灯光亮度/情景）。"""
        states = self.get_states_map()
        rows: list[dict[str, str]] = []
        for name, entity_id in catalog.devices.items():
            state_obj = states.get(entity_id)
            raw_state = state_obj.get("state", "missing") if state_obj else "missing"
            attrs = (state_obj.get("attributes") or {}) if state_obj else {}
            label = "未在HA中找到" if raw_state == "missing" else STATE_LABELS.get(raw_state, raw_state)
            domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
            extras: list[str] = []
            if domain == "climate" and raw_state not in ("off", "unavailable", "unknown", "missing"):
                tgt_t = attrs.get("temperature")
                cur_t = attrs.get("current_temperature")
                fan = attrs.get("fan_mode")
                if tgt_t is not None:
                    extras.append(f"设{int(round(float(tgt_t)))}°C")
                if cur_t is not None:
                    extras.append(f"室温{int(round(float(cur_t)))}°C")
                if fan:
                    extras.append(str(fan))
            elif domain == "climate" and raw_state == "off":
                cur_t = attrs.get("current_temperature")
                if cur_t is not None:
                    extras.append(f"室温{int(round(float(cur_t)))}°C")
            elif domain == "light" and raw_state == "on":
                bri = attrs.get("brightness")
                eff = attrs.get("effect")
                if isinstance(bri, (int, float)):
                    pct = max(1, min(100, int(round(float(bri) * 100 / 255))))
                    extras.append(f"亮度{pct}%")
                if eff and str(eff) != "Auto":
                    extras.append(f"{eff}模式")
            if extras:
                label = f"{label}（{' · '.join(extras)}）"
            rows.append(
                {
                    "name": name,
                    "entity_id": entity_id,
                    "state": raw_state,
                    "label": label,
                }
            )
        return rows

    def is_after_sunset(self) -> bool:
        """通过 Home Assistant 的 sun.sun 实体判断当前是否处于日落后（天黑）。"""
        self._require_token()
        resp = self._session.get(f"{self._base_url}/api/states/sun.sun", timeout=self._timeout)
        if resp.status_code != 200:
            return True
        return resp.json().get("state") == "below_horizon"

    def call_entity_action(
        self,
        device_name: str,
        entity_id: str,
        action: ActionType,
        dry_run: bool = False,
    ) -> ActionResult:
        """按实体域调用对应的 Home Assistant 控制服务。"""
        domain = entity_id.split(".", 1)[0] if "." in entity_id else "homeassistant"
        service_map = {"on": "turn_on", "off": "turn_off", "toggle": "toggle"}
        if action not in service_map:
            return ActionResult(device_name, entity_id, action, False, f"不支持的动作: {action}")

        service_name = service_map[action]
        # climate 域不支持 toggle，按 homeassistant 通用服务或报错处理
        target_domain = domain if domain in ("light", "switch", "climate") else "homeassistant"
        if target_domain == "climate" and action == "toggle":
            target_domain = "homeassistant"

        if dry_run:
            return ActionResult(
                device_name,
                entity_id,
                action,
                True,
                f"dry-run -> {target_domain}.{service_name}",
            )

        self._require_token()
        url = f"{self._base_url}/api/services/{target_domain}/{service_name}"
        try:
            resp = self._session.post(url, json={"entity_id": entity_id}, timeout=self._timeout)
        except requests.RequestException as exc:
            return ActionResult(device_name, entity_id, action, False, f"请求失败: {type(exc).__name__}")

        if 200 <= resp.status_code < 300:
            return ActionResult(device_name, entity_id, action, True, "成功")
        return ActionResult(device_name, entity_id, action, False, f"HTTP {resp.status_code}")

    def _post_service(self, domain: str, service: str, payload: dict[str, Any]) -> tuple[bool, str]:
        self._require_token()
        url = f"{self._base_url}/api/services/{domain}/{service}"
        try:
            resp = self._session.post(url, json=payload, timeout=self._timeout)
        except requests.RequestException as exc:
            return False, f"请求失败: {type(exc).__name__}"
        if 200 <= resp.status_code < 300:
            return True, "成功"
        return False, f"HTTP {resp.status_code}"

    def execute_rich_command(
        self,
        catalog: DeviceCatalog,
        cmd: DeviceCommand,
        pre_state_obj: dict[str, Any] | None = None,
        dry_run: bool = False,
    ) -> ActionResult:
        """执行带参数的高自由度控制（空调温度/模式/风速，或灯光亮度/色温/情景模式）。"""
        entity_id = catalog.devices.get(cmd.device_name, "")
        if not entity_id:
            return ActionResult(cmd.device_name, "", cmd.describe_action(), False, "未在 devices.yaml 中定义")

        if not cmd.has_params() and cmd.action in ("on", "off", "toggle"):
            return self.call_entity_action(cmd.device_name, entity_id, cmd.action, dry_run=dry_run)

        domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
        attrs = (pre_state_obj or {}).get("attributes") or {}
        cur_state = str((pre_state_obj or {}).get("state", "")).lower()

        if domain == "light":
            payload: dict[str, Any] = {"entity_id": entity_id}
            desc_parts: list[str] = []

            if cmd.effect and cmd.effect in VALID_LIGHT_EFFECTS:
                payload["effect"] = cmd.effect
                desc_parts.append(f"{cmd.effect}模式")

            target_bri: int | None = None
            if cmd.brightness_pct is not None:
                target_bri = max(1, min(100, int(cmd.brightness_pct)))
            elif cmd.brightness_delta is not None:
                cur_bri_raw = attrs.get("brightness")
                cur_pct = int(round(float(cur_bri_raw) * 100 / 255)) if isinstance(cur_bri_raw, (int, float)) else 60
                target_bri = max(10, min(100, cur_pct + int(cmd.brightness_delta)))
            if target_bri is not None:
                payload["brightness_pct"] = target_bri
                desc_parts.append(f"亮度{target_bri}%")

            if cmd.color_temp_kelvin is not None:
                min_k = int(attrs.get("min_color_temp_kelvin") or 3000)
                max_k = int(attrs.get("max_color_temp_kelvin") or 5700)
                clamped_k = max(min_k, min(max_k, int(cmd.color_temp_kelvin)))
                payload["color_temp_kelvin"] = clamped_k
                desc_parts.append(f"色温{clamped_k}K")

            desc = " · ".join(desc_parts) or "开启"
            if dry_run:
                return ActionResult(cmd.device_name, entity_id, cmd.describe_action(), True, f"dry-run -> light.turn_on ({desc})")
            ok, detail = self._post_service("light", "turn_on", payload)
            return ActionResult(cmd.device_name, entity_id, cmd.describe_action(), ok, desc if ok else detail)

        if domain == "climate":
            calls: list[tuple[str, dict[str, Any], str]] = []
            # 1. 若明确指定模式（制冷/制热/除湿/送风），先切模式（会自动开机）
            if cmd.hvac_mode and cmd.hvac_mode in VALID_HVAC_MODES:
                calls.append(
                    (
                        "set_hvac_mode",
                        {"entity_id": entity_id, "hvac_mode": cmd.hvac_mode},
                        HVAC_MODE_LABELS.get(cmd.hvac_mode, cmd.hvac_mode),
                    )
                )
            elif cur_state == "off":
                # 空调原为关闭且用户直接要求调温/调风时，先唤醒开机
                calls.append(("turn_on", {"entity_id": entity_id}, "已开机"))

            # 2. 目标温度或相对调温
            min_t = int(attrs.get("min_temp") or 16)
            max_t = int(attrs.get("max_temp") or 30)
            target_temp: int | None = None
            if cmd.temperature is not None:
                target_temp = max(min_t, min(max_t, int(cmd.temperature)))
            elif cmd.temp_delta is not None:
                base_t = attrs.get("temperature") or attrs.get("current_temperature") or 25
                target_temp = max(min_t, min(max_t, int(round(float(base_t))) + int(cmd.temp_delta)))
            if target_temp is not None:
                calls.append(("set_temperature", {"entity_id": entity_id, "temperature": target_temp}, f"{target_temp}°C"))

            # 3. 风速
            if cmd.fan_mode and cmd.fan_mode in VALID_FAN_MODES:
                calls.append(("set_fan_mode", {"entity_id": entity_id, "fan_mode": cmd.fan_mode}, cmd.fan_mode))

            if not calls:
                return self.call_entity_action(cmd.device_name, entity_id, "on", dry_run=dry_run)

            desc = " · ".join(c[2] for c in calls)
            if dry_run:
                svc_names = "+".join(f"climate.{c[0]}" for c in calls)
                return ActionResult(cmd.device_name, entity_id, cmd.describe_action(), True, f"dry-run -> {svc_names} ({desc})")

            for svc, payload, _label in calls:
                ok, detail = self._post_service("climate", svc, payload)
                if not ok:
                    return ActionResult(cmd.device_name, entity_id, cmd.describe_action(), False, f"{svc}失败: {detail}")
            return ActionResult(cmd.device_name, entity_id, cmd.describe_action(), True, f"已设置（{desc}）")

        # switch 等纯开关设备忽略亮度/温度参数，按开/关处理
        fallback_act: ActionType = cmd.action if cmd.action in ("on", "off", "toggle") else "on"
        return self.call_entity_action(cmd.device_name, entity_id, fallback_act, dry_run=dry_run)

    def execute_commands_verified(
        self,
        catalog: DeviceCatalog,
        commands: list[DeviceCommand],
        dry_run: bool = False,
        verify_delay_seconds: float = 2.0,
        retry_verify_delay_seconds: float = 2.5,
    ) -> list[ActionResult]:
        """高自由度批量执行引擎：
        - 纯开关类指令走原有的瞬时闭环验真 + 单次重试 + last_changed 防手动打架；
        - 参数调节类指令（空调温度/模式/风速、灯光亮度/色温/情景）下发后同步回读确认开机与在线状态。
        """
        if not commands:
            return []

        # 若全部是纯开关类动作，直接复用原有 execute_actions_verified 保持 100% 行为一致
        if all((not c.has_params()) and c.action in ("on", "off", "toggle") for c in commands):
            return self.execute_actions_verified(
                catalog,
                [(c.device_name, c.action) for c in commands],
                dry_run=dry_run,
                verify_delay_seconds=verify_delay_seconds,
                retry_verify_delay_seconds=retry_verify_delay_seconds,
            )

        states_map: dict[str, dict] = {}
        try:
            states_map = self.get_states_map()
        except Exception:
            states_map = {}

        final_results: list[ActionResult | None] = [None] * len(commands)
        simple_indices: list[int] = []
        simple_pairs: list[tuple[str, ActionType]] = []
        rich_pending: list[tuple[int, DeviceCommand, str, str]] = []

        for idx, cmd in enumerate(commands):
            if not cmd.has_params() and cmd.action in ("on", "off", "toggle"):
                simple_indices.append(idx)
                simple_pairs.append((cmd.device_name, cmd.action))
                continue

            entity_id = catalog.devices.get(cmd.device_name, "")
            pre_obj = states_map.get(entity_id) or {}
            pre_state = str(pre_obj.get("state", "missing")).lower()
            res = self.execute_rich_command(catalog, cmd, pre_state_obj=pre_obj, dry_run=dry_run)
            if dry_run or not res.ok:
                final_results[idx] = res
            else:
                rich_pending.append((idx, cmd, entity_id, pre_state))
                final_results[idx] = res

        # 合并处理同批中的纯开关动作
        if simple_pairs:
            simple_results = self.execute_actions_verified(
                catalog,
                simple_pairs,
                dry_run=dry_run,
                verify_delay_seconds=verify_delay_seconds,
                retry_verify_delay_seconds=retry_verify_delay_seconds,
            )
            for pos, res in zip(simple_indices, simple_results):
                final_results[pos] = res
        elif rich_pending and verify_delay_seconds > 0 and not dry_run:
            time.sleep(verify_delay_seconds)

        # 对带参数调节的设备回读一次状态，确认非离线且已处于开启状态
        if rich_pending and not dry_run:
            try:
                after_map = self.get_states_map()
            except Exception:
                after_map = {}
            for idx, cmd, entity_id, _pre_state in rich_pending:
                now_obj = after_map.get(entity_id) or {}
                now_state = str(now_obj.get("state", "missing")).lower()
                if not after_map:
                    continue
                if now_state in ("unavailable", "unknown", "missing"):
                    final_results[idx] = ActionResult(
                        cmd.device_name,
                        entity_id,
                        cmd.describe_action(),
                        False,
                        "设备离线/不可用，调节未生效（请检查开关或手动处理）",
                    )
                else:
                    prev_res = final_results[idx]
                    detail = prev_res.detail if prev_res else "已设置"
                    final_results[idx] = ActionResult(
                        cmd.device_name,
                        entity_id,
                        cmd.describe_action(),
                        True,
                        f"{detail}（已确认）",
                    )

        return [r for r in final_results if r is not None]

    def control_device(
        self,
        catalog: DeviceCatalog,
        device_name: str,
        action: ActionType,
        dry_run: bool = False,
    ) -> ActionResult:
        entity_id = catalog.devices.get(device_name)
        if not entity_id:
            return ActionResult(device_name, "", action, False, "未在 devices.yaml 中定义")
        return self.call_entity_action(device_name, entity_id, action, dry_run=dry_run)

    @staticmethod
    def _is_target_state_reached(entity_id: str, action: ActionType, state: str, pre_state: str = "") -> bool:
        """判断实体当前真实状态是否已达到预期目标状态。"""
        st = (state or "").strip().lower()
        if st in ("", "unavailable", "unknown", "missing"):
            return False
        domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
        if action == "off":
            return st == "off"
        if action == "on":
            if domain == "climate":
                return st != "off"
            return st == "on"
        if action == "toggle":
            return bool(pre_state) and st != pre_state.strip().lower()
        return False

    def _try_refresh_entity(self, entity_id: str) -> None:
        """对离线/无响应实体尝试调用一次 homeassistant.update_entity 主动刷新状态。"""
        if not entity_id or not self._has_token:
            return
        try:
            self._session.post(
                f"{self._base_url}/api/services/homeassistant/update_entity",
                json={"entity_id": entity_id},
                timeout=min(self._timeout, 5),
            )
        except requests.RequestException:
            pass

    def reload_integration_for_entity(
        self,
        entity_id: str,
        group_key: str = "xiaomi_home",
        cooldown_seconds: float = 300.0,
        wait_seconds: float = 4.0,
        force: bool = False,
    ) -> bool:
        """通过 Home Assistant 官方 homeassistant.reload_config_entry 原地热重载所属集成（无需重启 Docker）。

        用于解决路由器断网恢复后 ha_xiaomi_home / huawei_router 内部订阅卡死导致的假离线（unavailable）。
        内置按 group_key 的冷却时间，防止频繁重载。
        """
        if not entity_id or not self._has_token:
            return False

        now = time.monotonic()
        with self._reload_lock:
            last_ts = self._last_reload_ts.get(group_key, 0.0)
            if not force and cooldown_seconds > 0 and (now - last_ts) < cooldown_seconds:
                return False
            self._last_reload_ts[group_key] = now

        try:
            resp = self._session.post(
                f"{self._base_url}/api/services/homeassistant/reload_config_entry",
                json={"entity_id": entity_id},
                timeout=max(self._timeout, 15.0),
            )
            ok = 200 <= resp.status_code < 300
        except requests.RequestException as exc:
            logger.warning("热重载 HA 集成失败 (group=%s entity=%s): %s", group_key, entity_id, type(exc).__name__)
            return False

        if ok:
            logger.info("已触发 HA 集成原地热重载 (group=%s entity=%s)，等待 %.1fs 恢复...", group_key, entity_id, wait_seconds)
            if wait_seconds > 0:
                time.sleep(wait_seconds)
        else:
            logger.warning("热重载 HA 集成返回异常 HTTP %s (group=%s entity=%s)", resp.status_code, group_key, entity_id)
        return ok

    def execute_actions_verified(
        self,
        catalog: DeviceCatalog,
        actions: list[tuple[str, ActionType]],
        dry_run: bool = False,
        verify_delay_seconds: float = 2.0,
        retry_verify_delay_seconds: float = 2.5,
    ) -> list[ActionResult]:
        """批量执行设备控制并进行瞬时闭环状态回读校验（最多即时重试 1 次，总耗时 <5s，绝不后台蹲守）。

        防打架保证：
        - 校验与至多 1 次补发严格限定在指令下发后的数秒内同步完成；
        - 确认达标立刻结束；重试仍未达标/离线直接告警退出，绝不设立后台补关任务，
          彻底避免用户后续手动开灯被误关。
        """
        if not actions:
            return []

        states_map: dict[str, dict] = {}
        try:
            states_map = self.get_states_map()
        except Exception:
            states_map = {}

        final_results: list[ActionResult | None] = [None] * len(actions)
        # 待回读校验项: (index, device_name, entity_id, action, pre_state, pre_last_changed)
        pending_verify: list[tuple[int, str, str, ActionType, str, str]] = []

        for idx, (dev_name, action) in enumerate(actions):
            entity_id = catalog.devices.get(dev_name, "")
            if not entity_id:
                final_results[idx] = ActionResult(dev_name, "", action, False, "未在 devices.yaml 中定义")
                continue

            pre_obj = states_map.get(entity_id) or {}
            cur_state = str(pre_obj.get("state", "missing")).lower()
            pre_last_changed = str(pre_obj.get("last_changed", "") or "")

            # 脉冲/点动型按钮（仅电梯）：按一次生效后自动回弹，绝不做布尔稳态回读或二次补按
            if dev_name in PULSE_DEVICES:
                if action == "off":
                    final_results[idx] = ActionResult(
                        dev_name,
                        entity_id,
                        action,
                        True,
                        "脉冲按钮按完会自动恢复，无需关闭",
                    )
                    continue
                if cur_state in ("unavailable", "unknown", "missing") and not dry_run:
                    # 脉冲开关（电梯）若假离线，先尝试热重载一次集成拉活后再触发呼梯
                    if self.reload_integration_for_entity(entity_id, group_key="xiaomi_home", cooldown_seconds=300.0):
                        try:
                            refreshed_map = self.get_states_map()
                            cur_state = str((refreshed_map.get(entity_id) or {}).get("state", "missing")).lower()
                        except Exception:
                            pass
                if cur_state in ("unavailable", "unknown", "missing") and not dry_run:
                    final_results[idx] = ActionResult(
                        dev_name,
                        entity_id,
                        action,
                        False,
                        "设备离线/不可用，无法触发呼梯",
                    )
                    continue
                pulse_res = self.call_entity_action(dev_name, entity_id, "on", dry_run=dry_run)
                if dry_run:
                    final_results[idx] = ActionResult(
                        dev_name,
                        entity_id,
                        action,
                        pulse_res.ok,
                        f"{pulse_res.detail}（脉冲触发一次）",
                    )
                elif pulse_res.ok:
                    final_results[idx] = ActionResult(
                        dev_name,
                        entity_id,
                        action,
                        True,
                        "已按下一次（脉冲按钮会自动回弹）",
                    )
                else:
                    final_results[idx] = pulse_res
                continue

            if action in ("on", "off") and self._is_target_state_reached(entity_id, action, cur_state):
                skip_text = "原本已关闭，跳过" if action == "off" else "原本已开启，跳过"
                final_results[idx] = ActionResult(dev_name, entity_id, action, True, skip_text)
                continue

            res = self.call_entity_action(dev_name, entity_id, action, dry_run=dry_run)
            if dry_run or not res.ok:
                final_results[idx] = res
                continue

            pending_verify.append((idx, dev_name, entity_id, action, cur_state, pre_last_changed))

        if not pending_verify:
            return [r for r in final_results if r is not None]

        # 第一轮状态回读验真
        if verify_delay_seconds > 0:
            time.sleep(verify_delay_seconds)
        try:
            after_first = self.get_states_map()
        except Exception:
            after_first = {}

        need_retry: list[tuple[int, str, str, ActionType, str, str, str]] = []
        for idx, dev_name, entity_id, action, pre_state, pre_last_changed in pending_verify:
            now_obj = after_first.get(entity_id) or {}
            now_state = str(now_obj.get("state", "missing")).lower()
            now_last_changed = str(now_obj.get("last_changed", "") or "")
            if not after_first:
                # 极端情况 HA 临时查不到状态表，保留首轮结果并标提示
                final_results[idx] = ActionResult(dev_name, entity_id, action, True, "已下发（状态回读超时）")
                continue
            if self._is_target_state_reached(entity_id, action, now_state, pre_state):
                ok_msg = "已确认关闭" if action == "off" else ("已确认开启" if action == "on" else "已确认切换")
                final_results[idx] = ActionResult(dev_name, entity_id, action, True, ok_msg)
            elif (
                action in ("on", "off")
                and now_state == pre_state
                and pre_last_changed
                and now_last_changed
                and now_last_changed != pre_last_changed
            ):
                # 状态在指令发出后发生变化又切回原态（如关灯后 1 秒内用户手动开灯），尊重手动操作绝不补发！
                final_results[idx] = ActionResult(
                    dev_name,
                    entity_id,
                    action,
                    True,
                    "检测到指令后状态被手动切回，尊重手动操作不再补发",
                )
            else:
                need_retry.append((idx, dev_name, entity_id, action, pre_state, pre_last_changed, now_state))

        # 第二轮（最后一次）：仅对首轮未达标的设备即时补发 1 次
        if need_retry:
            # 若存在假离线（unavailable）设备，优先尝试原地热重载一次小米集成（5分钟防抖冷却）再补发控制！
            offline_items = [item for item in need_retry if item[6] in ("unavailable", "unknown", "missing")]
            if offline_items:
                reloaded = self.reload_integration_for_entity(
                    offline_items[0][2],
                    group_key="xiaomi_home",
                    cooldown_seconds=300.0,
                    wait_seconds=4.0,
                )
                if not reloaded:
                    for item in offline_items:
                        self._try_refresh_entity(item[2])

            still_pending: list[tuple[int, str, str, ActionType, str, str]] = []
            for idx, dev_name, entity_id, action, pre_state, pre_last_changed, first_state in need_retry:
                retry_res = self.call_entity_action(dev_name, entity_id, action, dry_run=False)
                if not retry_res.ok:
                    final_results[idx] = ActionResult(
                        dev_name,
                        entity_id,
                        action,
                        False,
                        f"重试下发失败：{retry_res.detail}",
                    )
                else:
                    still_pending.append((idx, dev_name, entity_id, action, pre_state, pre_last_changed))

            if still_pending:
                if retry_verify_delay_seconds > 0:
                    time.sleep(retry_verify_delay_seconds)
                try:
                    after_retry = self.get_states_map()
                except Exception:
                    after_retry = {}

                for idx, dev_name, entity_id, action, pre_state, pre_last_changed in still_pending:
                    now_obj = after_retry.get(entity_id) or {}
                    now_state = str(now_obj.get("state", "missing")).lower()
                    now_last_changed = str(now_obj.get("last_changed", "") or "")
                    if self._is_target_state_reached(entity_id, action, now_state, pre_state):
                        ok_msg = (
                            "重试1次后已确认关闭"
                            if action == "off"
                            else ("重试1次后已确认开启" if action == "on" else "重试1次后已确认切换")
                        )
                        final_results[idx] = ActionResult(dev_name, entity_id, action, True, ok_msg)
                    elif (
                        action in ("on", "off")
                        and now_state == pre_state
                        and pre_last_changed
                        and now_last_changed
                        and now_last_changed != pre_last_changed
                    ):
                        final_results[idx] = ActionResult(
                            dev_name,
                            entity_id,
                            action,
                            True,
                            "检测到指令后状态被手动切回，尊重手动操作不再补发",
                        )
                    elif now_state in ("unavailable", "unknown", "missing"):
                        final_results[idx] = ActionResult(
                            dev_name,
                            entity_id,
                            action,
                            False,
                            "设备离线/不可用，未执行成功（请检查开关或手动处理）",
                        )
                    else:
                        label = STATE_LABELS.get(now_state, now_state)
                        final_results[idx] = ActionResult(
                            dev_name,
                            entity_id,
                            action,
                            False,
                            f"重试后状态仍为「{label}」，未生效！请手动确认",
                        )

        return [r for r in final_results if r is not None]

    def run_mode(
        self,
        catalog: DeviceCatalog,
        mode_name: str,
        dry_run: bool = False,
    ) -> ModeExecutionResult:
        resolved = catalog.resolve_mode_name(mode_name)
        if not resolved:
            raise KeyError(f"未找到模式: {mode_name}")

        mode = catalog.modes[resolved]
        notes: list[str] = []
        planned: list[tuple[str, ActionType]] = [(dev, "off") for dev in mode.turn_off]

        if mode.turn_on:
            skip_on = False
            if mode.only_after_sunset and not dry_run:
                if not self.is_after_sunset():
                    skip_on = True
                    notes.append("当前为白天（未日落），按 only_after_sunset 配置跳过开启操作")
            if not skip_on:
                for dev in mode.turn_on:
                    planned.append((dev, "on"))

        results = self.execute_actions_verified(catalog, planned, dry_run=dry_run)

        return ModeExecutionResult(
            mode_name=resolved,
            dry_run=dry_run,
            results=tuple(results),
            notes=tuple(notes),
        )
