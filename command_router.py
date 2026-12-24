"""指令解析、家庭多成员聚合、自然口语规则与轻量 LLM 语义兜底路由模块。

同时支持：
1. HarmonyOS NEXT 地理围栏 App 发送的结构化 JSON 指令（含多成员 user 与 home_wifi 来源）；
2. 飞书文字与语音（ASR 识别后）自然口语指令：
   - 第一级（0.001s）：增强中文口语规则（支持简称、把字句、全关灯/空调、多动作连说）；
   - 第二级（1~4s）：本地轻量 Ollama（qwen3:1.7b）语义兜底（如“书房太暗了”“客厅好热”）。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any

from config import DEFAULT_HOUSEHOLD_STATE_PATH, DeviceCatalog, HotReloadCatalog
from ha_client import ActionType, DeviceCommand, HomeAssistantClient
from household import HouseholdStateManager
from lan_presence import probe_members_lan
from llm_intent import LocalLLMIntentParser

MENTION_PATTERN = re.compile(r"@_user_\d+\s*")

GEOFENCE_ACTION_MAP: dict[str, str] = {
    "leave": "leave_home",
    "exit": "leave_home",
    "leave_home": "leave_home",
    "arrive": "arrive_home",
    "enter": "arrive_home",
    "arrive_home": "arrive_home",
}

ALL_LIGHTS: tuple[str, ...] = ("客厅大灯", "主卧灯", "书房灯", "衣帽间灯")
ALL_ACS: tuple[str, ...] = ("客厅空调", "主卧空调", "书房空调", "衣帽间空调")
ALL_LIGHTS_AND_ACS: tuple[str, ...] = ALL_LIGHTS + ALL_ACS

# 常用口语简称映射（注：自动离家/回家由 devices.yaml 的 modes 单独控制，不受此处影响；
# 语音中支持电梯、晒龟灯、单说空调/灯、任意顺序灯+空调组合）
SPOKEN_DEVICE_ALIASES: dict[str, tuple[str, ...]] = {
    # 单盏照明灯
    "客厅灯": ("客厅大灯",),
    "客厅主灯": ("客厅大灯",),
    "大厅灯": ("客厅大灯",),
    "主卧大灯": ("主卧灯",),
    "卧室灯": ("主卧灯",),
    "卧室大灯": ("主卧灯",),
    "书房大灯": ("书房灯",),
    "衣帽间大灯": ("衣帽间灯",),
    # 语音开放：晒龟灯 & 电梯
    "晒龟灯": ("晒龟灯",),
    "晒龟": ("晒龟灯",),
    "乌龟灯": ("晒龟灯",),
    "乌龟的灯": ("晒龟灯",),
    "龟灯": ("晒龟灯",),
    "晒背灯": ("晒龟灯",),
    "晒归灯": ("晒龟灯",),
    "乌归灯": ("晒龟灯",),
    "阳台灯": ("晒龟灯",),
    "阳台乌龟灯": ("晒龟灯",),
    "电梯": ("电梯",),
    "呼梯": ("电梯",),
    "电梯开关": ("电梯",),
    "电替": ("电梯",),
    # 单台空调
    "客厅空调": ("客厅空调",),
    "大厅空调": ("客厅空调",),
    "主卧空调": ("主卧空调",),
    "卧室空调": ("主卧空调",),
    "书房空调": ("书房空调",),
    "衣帽间空调": ("衣帽间空调",),
    # 全部照明灯
    "所有灯": ALL_LIGHTS,
    "全部灯": ALL_LIGHTS,
    "全屋灯": ALL_LIGHTS,
    "家里灯": ALL_LIGHTS,
    "家里的灯": ALL_LIGHTS,
    "所有的灯": ALL_LIGHTS,
    "全部的灯": ALL_LIGHTS,
    "所有照明": ALL_LIGHTS,
    "全部照明": ALL_LIGHTS,
    "灯": ALL_LIGHTS,
    # 全部空调（修复单说“空调”或口吃“空空调”无法匹配的问题）
    "空调": ALL_ACS,
    "空空调": ALL_ACS,
    "所有空调": ALL_ACS,
    "全部空调": ALL_ACS,
    "全屋空调": ALL_ACS,
    "家里空调": ALL_ACS,
    "家里的空调": ALL_ACS,
    "所有的空调": ALL_ACS,
    "全部的空调": ALL_ACS,
    # 灯与空调任意顺序组合
    "所有灯和空调": ALL_LIGHTS_AND_ACS,
    "全部灯和空调": ALL_LIGHTS_AND_ACS,
    "全屋灯和空调": ALL_LIGHTS_AND_ACS,
    "灯和空调": ALL_LIGHTS_AND_ACS,
    "灯跟空调": ALL_LIGHTS_AND_ACS,
    "灯与空调": ALL_LIGHTS_AND_ACS,
    "空调和灯": ALL_LIGHTS_AND_ACS,
    "空调跟灯": ALL_LIGHTS_AND_ACS,
    "空调与灯": ALL_LIGHTS_AND_ACS,
    "所有空调和灯": ALL_LIGHTS_AND_ACS,
    "全部空调和灯": ALL_LIGHTS_AND_ACS,
    "全屋空调和灯": ALL_LIGHTS_AND_ACS,
    "灯和所有空调": ALL_LIGHTS_AND_ACS,
    "空调和所有灯": ALL_LIGHTS_AND_ACS,
}

LEADING_FILLER_RE = re.compile(
    r"^(?:请你|请|你要|你帮我|帮我|帮我们|帮忙|麻烦你|麻烦|给我|我想|我要|能不能|可以|顺便|顺手|然后|再|快点|赶快|赶紧|快|现在|把家里|家里)+"
)
TRAILING_FILLER_RE = re.compile(r"(?:一下|下|吧|啊|呀|呢|了|哦|哈|好吗|行吗|呗|[。？！，,!.?~～\s])+$")

# 纯情景铺垫子句（与明确设备子句连说时不阻断规则命中，如「我要睡觉了，把空调和灯都关」）
PREAMBLE_CLAUSE_RE = re.compile(
    r"^(?:我(?:们)?(?:要|准备|想|打算)?(?:睡觉|睡|休息|出门|下楼|上楼|回家|看电视|看书)|"
    r"(?:太冷|好冷|有点冷|太热|好热|有点热|太暗|好暗|有点暗|太亮|好亮)|"
    r"(?:帮我个忙|麻烦一下|对了|另外|顺便说一下))$"
)
# 含排除/条件词时交由本地大模型深度语义理解，避免规则误操作
EXCLUSION_WORDS = ("除了", "不要", "别关", "别开", "留着", "只留", "剩下", "其余", "其他")

CN_NUM_MAP: dict[str, int] = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


@dataclass(frozen=True)
class RouteResponse:
    ok: bool
    reply_text: str
    ignored: bool = False


class CommandRouter:
    """将文本、语音识别结果或 JSON 指令路由到 HomeAssistantClient 与 HouseholdStateManager。"""

    def __init__(
        self,
        ha_client: HomeAssistantClient,
        catalog_loader: HotReloadCatalog,
        geofence_cooldown_seconds: int = 30,
        household_manager: HouseholdStateManager | None = None,
        llm_parser: LocalLLMIntentParser | None = None,
    ) -> None:
        self._ha = ha_client
        self._catalog_loader = catalog_loader
        self._cooldown = max(0, geofence_cooldown_seconds)
        self._household = household_manager or HouseholdStateManager(DEFAULT_HOUSEHOLD_STATE_PATH)
        self._llm = llm_parser
        self._last_geofence_ts: dict[str, float] = {}

    def handle_message(
        self,
        raw_text: str,
        dry_run: bool = False,
        allow_llm: bool = False,
    ) -> RouteResponse:
        text = MENTION_PATTERN.sub("", (raw_text or "")).strip()
        if not text:
            return RouteResponse(False, "收到空指令。发送「帮助」查看可用指令。", ignored=True)

        catalog = self._catalog_loader.get()

        # 1. 优先尝试解析 JSON 结构化指令（供 HarmonyOS NEXT 地理围栏端使用）
        if text.startswith("{") and text.endswith("}"):
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                return RouteResponse(False, "JSON 指令格式错误，请检查语法。")
            if isinstance(payload, dict):
                return self._handle_json(payload, catalog, dry_run=dry_run)

        # 2. 自然语言 / 口语 / 快捷文本指令
        return self._handle_text(text, catalog, dry_run=dry_run, allow_llm=allow_llm)

    def _handle_json(
        self,
        payload: dict[str, Any],
        catalog: DeviceCatalog,
        dry_run: bool = False,
    ) -> RouteResponse:
        if str(payload.get("event", "")).lower() == "geofence":
            raw_action = str(payload.get("action", "")).strip().lower()
            mode_name = GEOFENCE_ACTION_MAP.get(raw_action, raw_action)
            resolved = catalog.resolve_mode_name(mode_name)
            if not resolved:
                return RouteResponse(False, f"地理围栏事件指定了未知模式: {raw_action}")

            user = str(payload.get("user", "")).strip()
            source = str(payload.get("source", "geofence")).strip().lower() or "geofence"
            distance = payload.get("distance_m")
            lan_ip = str(payload.get("lan_ip") or "").strip()
            force = bool(payload.get("force", False))
            bypass_household = bool(payload.get("bypass_household", False))

            # 若手机在家连 Wi-Fi 时携带了局域网 IP，自动学习/更新（无需路由器配静态 IP）
            if user and lan_ip and not dry_run and (source == "home_wifi" or resolved == "arrive_home"):
                self._household.learn_member_lan_ip(user, lan_ip, persist=True)

            cooldown_key = f"{user}:{resolved}" if user else resolved
            now = time.monotonic()
            last_ts = self._last_geofence_ts.get(cooldown_key, 0.0)
            if not force and self._cooldown > 0 and (now - last_ts) < self._cooldown:
                remain = int(self._cooldown - (now - last_ts))
                return RouteResponse(
                    True,
                    f"地理围栏事件 `{cooldown_key}` 处于防抖冷却期（剩余约 {remain} 秒），已跳过重复触发。",
                    ignored=True,
                )

            if catalog.members and user and not bypass_household and resolved in ("leave_home", "arrive_home"):
                target_zone = "AWAY" if resolved == "leave_home" else "HOME"
                calibration_notes: list[str] = []

                if not dry_run:
                    router_states: dict[str, bool | None] = {}
                    if catalog.router_trackers:
                        try:
                            router_states = self._ha.get_router_tracker_states(
                                catalog.router_trackers,
                                list(catalog.members),
                            )
                        except Exception:
                            router_states = {}

                    # 防室内漂移双保险：若华为路由器确认发送者本人此刻仍真实连在家里 Wi-Fi，拦截误报离家！
                    if resolved == "leave_home" and not force and router_states.get(user) is True:
                        self._household.calibrate_members_on_event(
                            members=catalog.members,
                            probe_results={user: True},
                            offline_grace_seconds=0,
                            exclude_user=None,
                            persist=True,
                            authoritative=True,
                        )
                        return RouteResponse(
                            True,
                            f"🛡️ 收到「{user}」离家围栏事件，但华为路由器确认其当前仍连接家庭 Wi-Fi，判定为室内漂移已拦截，**不关灯**。",
                        )

                    # 优先用权威华为路由器校准其他成员；未配置路由器的成员回退到局域网 IP 探测
                    router_others = {
                        m: val
                        for m, val in router_states.items()
                        if m != user and val is not None
                    }
                    if router_others:
                        calibration_notes.extend(
                            self._household.calibrate_members_on_event(
                                members=catalog.members,
                                probe_results=router_others,
                                offline_grace_seconds=catalog.router_offline_grace_seconds,
                                exclude_user=user,
                                persist=True,
                                authoritative=True,
                            )
                        )

                    effective_lan = self._household.get_effective_lan_devices(catalog.lan_devices)
                    fallback_members = [
                        m for m in catalog.members if m != user and m not in router_others and effective_lan.get(m)
                    ]
                    if fallback_members:
                        probe_res = probe_members_lan(effective_lan, fallback_members, aggressive=True)
                        calibration_notes.extend(
                            self._household.calibrate_members_on_event(
                                members=catalog.members,
                                probe_results=probe_res,
                                offline_grace_seconds=catalog.lan_offline_grace_seconds,
                                exclude_user=user,
                                persist=True,
                                authoritative=False,
                            )
                        )

                decision = self._household.update_member(
                    members=catalog.members,
                    user=user,
                    target_state=target_zone,
                    distance_m=distance if isinstance(distance, (int, float)) else None,
                    source=source,
                    persist=not dry_run,
                    calibration_notes=calibration_notes,
                )
                if not dry_run:
                    self._last_geofence_ts[cooldown_key] = now

                if decision.trigger_mode:
                    result = self._ha.run_mode(catalog, decision.trigger_mode, dry_run=dry_run)
                    return RouteResponse(result.all_ok, f"{decision.summary}\n{result.format_summary()}")
                return RouteResponse(True, decision.summary, ignored=decision.silent)

            result = self._ha.run_mode(catalog, resolved, dry_run=dry_run)
            if not dry_run:
                self._last_geofence_ts[cooldown_key] = now

            user_tag = f"（{user}）" if user else ""
            dist_tag = f"（距离: {distance}m）" if distance is not None else ""
            header = f"📍 收到地理围栏事件{user_tag}{dist_tag}\n"
            return RouteResponse(result.all_ok, header + result.format_summary())

        cmd = str(payload.get("cmd", "")).strip().lower()
        if cmd == "mode":
            mode_name = str(payload.get("name", "")).strip()
            return self._exec_mode(mode_name, catalog, dry_run=dry_run)

        if cmd == "device":
            action_raw = str(payload.get("action", "")).strip().lower()
            action = self._normalize_action(action_raw)
            if not action:
                return RouteResponse(False, f"不支持的设备动作: {action_raw}（仅支持 on/off/toggle）")
            target = payload.get("name")
            names = [str(x).strip() for x in target] if isinstance(target, list) else [str(target or "").strip()]
            names = [n for n in names if n]
            if not names:
                return RouteResponse(False, "device 指令缺少 name 字段。")
            return self._exec_devices(names, action, catalog, dry_run=dry_run)

        if cmd == "status":
            return self._query_status(catalog)

        if cmd == "list":
            return RouteResponse(True, self._format_catalog(catalog))

        if cmd in ("household", "members"):
            return RouteResponse(
                True,
                self._household.format_status(catalog.members, catalog.lan_devices, catalog.router_trackers),
            )

        return RouteResponse(False, "未识别的 JSON 指令，请提供 event=geofence 或 cmd=mode/device/status/list/household。")

    @staticmethod
    def _clean_utterance(text: str) -> str:
        s = text.strip()
        # 容错常见语音口吃/识别重字
        s = s.replace("空空调", "空调").replace("电电梯", "电梯").replace("晒归灯", "晒龟灯").replace("乌归灯", "乌龟灯")
        s = TRAILING_FILLER_RE.sub("", s).strip()
        s = LEADING_FILLER_RE.sub("", s).strip()
        s = TRAILING_FILLER_RE.sub("", s).strip()
        return s

    @staticmethod
    def _parse_cn_or_digit_int(token: str) -> int | None:
        t = token.strip()
        if t.isdigit():
            return int(t)
        if t in CN_NUM_MAP:
            return CN_NUM_MAP[t]
        m = re.match(r"^([一二三])十([一二三四五六七八九]?)$", t)
        if m:
            tens = CN_NUM_MAP[m.group(1)] * 10
            ones = CN_NUM_MAP.get(m.group(2), 0)
            return tens + ones
        return None

    @staticmethod
    def _resolve_device_tokens(raw_targets: str, catalog: DeviceCatalog) -> list[str]:
        """将口语中的设备名（支持“和/跟/以及/、/，”拼接与简称）展开为 devices.yaml 中的真实设备名列表。"""
        cleaned = re.sub(r"[都全给也的]+$", "", raw_targets.strip())
        # 先整体查表，保留“空调和灯”“所有灯和空调”等复合别名
        whole = re.sub(r"^的+|的+$", "", cleaned)
        if whole in catalog.devices:
            return [whole]
        if whole in SPOKEN_DEVICE_ALIASES:
            return [m for m in SPOKEN_DEVICE_ALIASES[whole] if m in catalog.devices]
        whole_compact = whole.replace("的", "")
        if whole_compact in catalog.devices:
            return [whole_compact]
        if whole_compact in SPOKEN_DEVICE_ALIASES:
            return [m for m in SPOKEN_DEVICE_ALIASES[whole_compact] if m in catalog.devices]

        tokens = [
            t.strip()
            for t in re.split(r"(?:[,，、\s]+|以及|还有|和|跟|与)", cleaned)
            if t.strip()
        ]
        resolved: list[str] = []
        for tok in tokens:
            t = re.sub(r"^的+|的+$", "", tok)
            if not t:
                continue
            if t in catalog.devices:
                resolved.append(t)
                continue
            if t in SPOKEN_DEVICE_ALIASES:
                for mapped in SPOKEN_DEVICE_ALIASES[t]:
                    if mapped in catalog.devices:
                        resolved.append(mapped)
                continue
            # 容错：去掉中间的“的”，例如 “主卧的灯” -> “主卧灯”
            compact = t.replace("的", "")
            if compact in catalog.devices:
                resolved.append(compact)
                continue
            if compact in SPOKEN_DEVICE_ALIASES:
                for mapped in SPOKEN_DEVICE_ALIASES[compact]:
                    if mapped in catalog.devices:
                        resolved.append(mapped)
                continue
            # 保留未匹配 token 让外层判断
            resolved.append(t)
        # 保序去重
        return list(dict.fromkeys(resolved))

    def _try_parse_rich_clause(
        self,
        clause: str,
        catalog: DeviceCatalog,
    ) -> list[DeviceCommand]:
        """解析高自由度快捷情景与参数调节子句（电梯/晒龟灯口语、空调温度/模式/风速、灯光亮度/色温/情景）。"""
        c = self._clean_utterance(clause)
        if not c:
            return []

        # 1. 电梯语音快捷句式（全面开放）
        if "电梯" in catalog.devices:
            if re.match(r"^(?:叫|按|呼|打|开|启动|来个|叫个|叫一下|按一下|帮我叫).*?电梯$", c) or c in ("呼梯", "叫梯", "按梯"):
                return [DeviceCommand("电梯", "on")]
            if re.match(r"^(?:关|关闭|关掉|取消|停|停止).*?电梯$", c):
                return [DeviceCommand("电梯", "off")]

        # 2. 晒龟灯语音快捷句式（全面开放）
        if "晒龟灯" in catalog.devices:
            if re.search(r"(?:给乌龟开灯|乌龟晒背|给乌龟晒背|开乌龟|开晒龟|开龟灯)", c):
                return [DeviceCommand("晒龟灯", "on")]
            if re.search(r"(?:给乌龟关灯|乌龟不晒|乌龟睡觉|关乌龟|关晒龟|关龟灯)", c):
                return [DeviceCommand("晒龟灯", "off")]

        # 3. 空调参数调节（温度 / 相对调温 / 制冷制热除湿送风 / 风速）
        if "空调" in c:
            hvac_mode: str | None = None
            if any(k in c for k in ("制冷", "冷风", "凉风")):
                hvac_mode = "cool"
            elif any(k in c for k in ("制热", "暖风", "热风", "取暖")):
                hvac_mode = "heat"
            elif "除湿" in c:
                hvac_mode = "dry"
            elif "送风" in c:
                hvac_mode = "fan_only"

            fan_mode: str | None = None
            if any(k in c for k in ("低风", "小风", "微风", "一档")):
                fan_mode = "低风"
            elif any(k in c for k in ("中风", "中等风", "二档")):
                fan_mode = "中风"
            elif any(k in c for k in ("高风", "大风", "强风", "最大风", "三档")):
                fan_mode = "高风"
            elif "自动风" in c:
                fan_mode = "自动"

            temperature: int | None = None
            temp_delta: int | None = None
            m_delta = re.search(r"(调高|升高|加|高|调低|降低|减|低)\s*([0-9一二两三四五])?\s*(?:度|℃|一点|些)", c)
            if m_delta:
                verb = m_delta.group(1)
                num = self._parse_cn_or_digit_int(m_delta.group(2) or "") if m_delta.group(2) else 2
                step = num or 2
                temp_delta = step if verb in ("调高", "升高", "加", "高") else -step
            else:
                m_temp = re.search(r"([123][0-9]|[一二三]十[一二三四五六七八九]?)\s*(?:度|℃)", c)
                if m_temp:
                    val = self._parse_cn_or_digit_int(m_temp.group(1))
                    if val is not None and 16 <= val <= 30:
                        temperature = val

            if any(v is not None for v in (hvac_mode, fan_mode, temperature, temp_delta)):
                ac_targets: list[str] = []
                room_ac_map = (
                    (("客厅", "大厅"), "客厅空调"),
                    (("主卧", "卧室"), "主卧空调"),
                    (("书房",), "书房空调"),
                    (("衣帽间",), "衣帽间空调"),
                )
                for keys, dev in room_ac_map:
                    if any(k in c for k in keys) and dev in catalog.devices:
                        ac_targets.append(dev)
                if not ac_targets:
                    ac_targets = [d for d in ALL_ACS if d in catalog.devices]
                return [
                    DeviceCommand(
                        device_name=dev,
                        action="on" if any(k in c for k in ("开", "打开", "开启")) else "set",
                        hvac_mode=hvac_mode,
                        temperature=temperature,
                        temp_delta=temp_delta,
                        fan_mode=fan_mode,
                    )
                    for dev in ac_targets
                ]

        # 4. 照明灯参数调节（亮度 / 调亮调暗 / 色温 / 情景模式）
        if "灯" in c and not any(k in c for k in ("晒龟", "乌龟", "龟灯")):
            effect: str | None = None
            for eff in ("阅读", "月光", "电视", "温馨", "冬暖", "夏凉"):
                if eff in c:
                    effect = eff
                    break
            if effect is None and "自动模式" in c:
                effect = "Auto"

            brightness_pct: int | None = None
            brightness_delta: int | None = None
            m_bri = re.search(r"(?:亮度|调到|调成|设为|调至)\s*(\d{1,3})\s*%?", c)
            if m_bri:
                val = int(m_bri.group(1))
                if 1 <= val <= 100:
                    brightness_pct = val
            elif "最亮" in c:
                brightness_pct = 100
            elif "最暗" in c:
                brightness_pct = 10
            elif any(k in c for k in ("调亮", "亮一点", "亮一些", "加亮")):
                brightness_delta = 25
            elif any(k in c for k in ("调暗", "暗一点", "暗一些", "变暗")):
                brightness_delta = -25

            color_temp_kelvin: int | None = None
            m_kelvin = re.search(r"([345]\d{3})\s*[kK]", c)
            if m_kelvin:
                color_temp_kelvin = int(m_kelvin.group(1))
            elif any(k in c for k in ("暖光", "黄光", "暖色")):
                color_temp_kelvin = 3000
            elif any(k in c for k in ("白光", "冷光", "冷白")):
                color_temp_kelvin = 5700
            elif any(k in c for k in ("中性光", "自然光")):
                color_temp_kelvin = 4200

            if any(v is not None for v in (effect, brightness_pct, brightness_delta, color_temp_kelvin)):
                light_targets: list[str] = []
                room_light_map = (
                    (("客厅", "大厅"), "客厅大灯"),
                    (("主卧", "卧室"), "主卧灯"),
                    (("书房",), "书房灯"),
                    (("衣帽间",), "衣帽间灯"),
                )
                for keys, dev in room_light_map:
                    if any(k in c for k in keys) and dev in catalog.devices:
                        light_targets.append(dev)
                if not light_targets:
                    light_targets = [d for d in ALL_LIGHTS if d in catalog.devices]
                return [
                    DeviceCommand(
                        device_name=dev,
                        action="set",
                        brightness_pct=brightness_pct,
                        brightness_delta=brightness_delta,
                        color_temp_kelvin=color_temp_kelvin,
                        effect=effect,
                    )
                    for dev in light_targets
                ]

        return []

    def _try_parse_spoken_clause(
        self,
        clause: str,
        catalog: DeviceCatalog,
    ) -> list[DeviceCommand]:
        """解析单条口语子句，如「你要把空空调也关掉」「把空调和灯都关」「客厅空调制冷26度」「叫电梯」。"""
        c = self._clean_utterance(clause)
        if not c:
            return []

        # 先尝试高自由度快捷情景与参数调节
        rich_cmds = self._try_parse_rich_clause(c, catalog)
        if rich_cmds:
            return rich_cmds

        action_token = ""
        target_part = ""

        # 句式 1：「把 X 全部/都/也/一起/给 打开/关掉/关了/关」
        m_ba = re.match(
            r"^把(.+?)(?:全部|全都|统统|一并|一起|都|也|全|给)*?(打开|开启|开一下|开|关闭|关掉|关了|关一下|关|切换)$",
            c,
        )
        if m_ba:
            target_part = m_ba.group(1).strip()
            action_token = m_ba.group(2).strip()
        else:
            # 句式 2：「打开/关闭/开/关/切换 X」
            m_prefix = re.match(
                r"^(打开|开启|开|关闭|关掉|关|切换|on|off|toggle)\s*(.+)$",
                c,
                flags=re.IGNORECASE,
            )
            if m_prefix:
                action_token = m_prefix.group(1).strip()
                target_part = m_prefix.group(2).strip()
            else:
                # 句式 3：「X 全部/都/也 打开/关闭/关掉/关」
                m_suffix = re.match(
                    r"^(.+?)(?:全部|全都|统统|一并|一起|都|也|全|给)*?(打开|开启|开一下|关闭|关掉|关了|关一下|关|切换)$",
                    c,
                )
                if m_suffix:
                    target_part = m_suffix.group(1).strip()
                    action_token = m_suffix.group(2).strip()

        if not action_token or not target_part:
            return []

        action = self._normalize_action(action_token)
        if not action:
            return []

        names = self._resolve_device_tokens(target_part, catalog)
        if not names or not all(n in catalog.devices for n in names):
            return []
        return [DeviceCommand(device_name=n, action=action) for n in names]

    def _handle_text(
        self,
        text: str,
        catalog: DeviceCatalog,
        dry_run: bool = False,
        allow_llm: bool = False,
    ) -> RouteResponse:
        cleaned = self._clean_utterance(text)
        lower = cleaned.lower()

        if lower in ("帮助", "help", "?", "？"):
            return RouteResponse(True, self._format_help(catalog))

        if lower in ("状态", "status", "查状态", "查灯状态", "看看灯状态", "查看状态", "看下状态", "灯开着吗"):
            return self._query_status(catalog)

        if lower in ("恢复设备", "重载米家", "重载集成", "刷新米家", "重连米家", "重启米家", "修复离线"):
            return self._reload_integrations(catalog, dry_run=dry_run)

        if lower in ("列表", "设备", "模式", "list"):
            return RouteResponse(True, self._format_catalog(catalog))

        if lower in ("家庭", "成员", "家庭状态", "成员状态", "查家庭", "household", "members"):
            return RouteResponse(
                True,
                self._household.format_status(catalog.members, catalog.lan_devices, catalog.router_trackers),
            )

        if lower in ("校准", "wifi校准", "查wifi", "局域网校准", "路由器校准"):
            if catalog.router_trackers:
                try:
                    router_states = self._ha.get_router_tracker_states(catalog.router_trackers, list(catalog.members))
                except Exception as exc:
                    return RouteResponse(False, f"读取华为路由器状态失败：{exc}")
                valid_bools = {k: v for k, v in router_states.items() if v is not None}
                notes = self._household.calibrate_members_on_event(
                    members=catalog.members,
                    probe_results=valid_bools,
                    offline_grace_seconds=catalog.router_offline_grace_seconds,
                    exclude_user=None,
                    persist=not dry_run,
                    authoritative=True,
                )
                probe_lines = []
                for name in catalog.members:
                    if name not in router_states:
                        continue
                    val = router_states[name]
                    st_str = "🟢 路由器在线" if val is True else ("⚫ 路由器断连" if val is False else "🟡 路由器暂不可用")
                    probe_lines.append(f"- {name}：{st_str}")
                body = "📡 华为路由器实时校准完成：\n" + "\n".join(probe_lines)
                if notes:
                    body += "\n" + "\n".join(notes)
                body += "\n\n" + self._household.format_status(
                    catalog.members,
                    catalog.lan_devices,
                    catalog.router_trackers,
                )
                return RouteResponse(True, body)

            effective_lan = self._household.get_effective_lan_devices(catalog.lan_devices)
            if not effective_lan:
                return RouteResponse(
                    True,
                    "暂未配置华为路由器追踪实体，也未学习到成员 Wi-Fi IP。请先在 HA 添加华为路由器集成或在家打开一次手机 App。",
                )
            probe_res = probe_members_lan(effective_lan, list(catalog.members), aggressive=True)
            notes = self._household.calibrate_members_on_event(
                members=catalog.members,
                probe_results=probe_res,
                offline_grace_seconds=catalog.lan_offline_grace_seconds,
                exclude_user=None,
                persist=not dry_run,
                authoritative=False,
            )
            probe_lines = [
                f"- {name}（{effective_lan[name]}）：{'🟢 Wi-Fi在线' if ok else '⚫ Wi-Fi离线'}"
                for name, ok in probe_res.items()
            ]
            body = "📶 实时局域网 Wi-Fi 校准完成：\n" + "\n".join(probe_lines)
            if notes:
                body += "\n" + "\n".join(notes)
            body += "\n\n" + self._household.format_status(catalog.members, catalog.lan_devices, catalog.router_trackers)
            return RouteResponse(True, body)

        m_member = re.match(r"^(?:设为在家|标记在家|在家)\s+(.+)$", cleaned)
        if m_member:
            return self._manual_set_member(catalog, m_member.group(1).strip(), "HOME", dry_run=dry_run)

        m_member_away = re.match(r"^(?:设为离家|标记离家|离家标记)\s+(.+)$", cleaned)
        if m_member_away:
            return self._manual_set_member(catalog, m_member_away.group(1).strip(), "AWAY", dry_run=dry_run)

        m_mode = re.match(r"^(?:模式|mode|执行模式|开启模式)\s*(.+)$", cleaned, flags=re.IGNORECASE)
        if m_mode and catalog.resolve_mode_name(m_mode.group(1).strip()):
            return self._exec_mode(m_mode.group(1).strip(), catalog, dry_run=dry_run)

        # 直接命中模式名或中文别名（如 "离家" / "回家" / "出门"）
        if catalog.resolve_mode_name(cleaned):
            return self._exec_mode(cleaned, catalog, dry_run=dry_run)

        # 第一级增强口语规则：
        has_exclusion = any(w in text for w in EXCLUSION_WORDS)

        # 睡眠直通规则：无论句子多长，只要提到「睡」（睡觉/睡了/睡）或「晚安」且无排除词、非说「乌龟睡觉」，
        # 0 秒直接关闭全部 4 盏照明灯 + 4 台空调（绝不碰晒龟灯与电梯）
        if (
            ("睡" in text or "晚安" in text)
            and not has_exclusion
            and not any(k in text for k in ("乌龟", "晒龟", "龟灯"))
        ):
            sleep_cmds = [DeviceCommand(device_name=d, action="off") for d in ALL_LIGHTS_AND_ACS if d in catalog.devices]
            if sleep_cmds:
                return self._exec_commands(sleep_cmds, catalog, dry_run=dry_run)

        # 支持单句多动作（含排除词时跳过规则直接交由大模型深度语义理解）
        clauses = [c.strip() for c in re.split(r"[，,。；;！!]|顺便|然后|并且|同时", text) if c.strip()]
        planned_commands: list[DeviceCommand] = []
        if clauses and not has_exclusion:
            all_clauses_ok = True
            for clause in clauses:
                # 多子句连说时，先跳过纯情景铺垫（如「我要睡觉了，把空调和灯都关」），避免与后续明确设备重复
                raw_c = TRAILING_FILLER_RE.sub("", clause.strip()).strip()
                if len(clauses) > 1 and PREAMBLE_CLAUSE_RE.match(raw_c):
                    continue
                parsed = self._try_parse_spoken_clause(clause, catalog)
                if parsed:
                    planned_commands.extend(parsed)
                    continue
                all_clauses_ok = False
                break
            if all_clauses_ok and planned_commands:
                return self._exec_commands(planned_commands, catalog, dry_run=dry_run)

        # 兼容传统精确前缀指令（包括提示未定义设备）
        if not has_exclusion:
            m_dev = re.match(r"^(打开|开启|开|关闭|关掉|关|切换|on|off|toggle)\s+(.+)$", cleaned, flags=re.IGNORECASE)
            if m_dev:
                action = self._normalize_action(m_dev.group(1))
                names = self._resolve_device_tokens(m_dev.group(2), catalog)
                if action and names and all(n in catalog.devices for n in names):
                    return self._exec_devices(names, action, catalog, dry_run=dry_run)

        # 第二级：轻量本地 Ollama 高自由度语义兜底（支持任意口语、排除句式、多设备组合、温度/亮度/电梯/晒龟灯）
        if allow_llm and self._llm and self._llm.enabled:
            llm_res = self._llm.parse(text, catalog)
            if llm_res:
                tag = f"🧠 智能语义解析（{self._llm.model} · {llm_res.elapsed_seconds:.1f}s）"
                if llm_res.intent == "status":
                    resp = self._query_status(catalog)
                    return RouteResponse(resp.ok, f"{tag}\n{resp.reply_text}")
                if llm_res.intent == "household":
                    return RouteResponse(
                        True,
                        f"{tag}\n{self._household.format_status(catalog.members, catalog.lan_devices, catalog.router_trackers)}",
                    )
                if llm_res.intent == "mode" and llm_res.mode and catalog.resolve_mode_name(llm_res.mode):
                    resp = self._exec_mode(llm_res.mode, catalog, dry_run=dry_run)
                    return RouteResponse(resp.ok, f"{tag}\n{resp.reply_text}")
                if llm_res.intent == "control" and llm_res.actions:
                    cmds: list[DeviceCommand] = []
                    for item in llm_res.actions:
                        act: ActionType | None = "set" if item.action == "set" else self._normalize_action(item.action)
                        if act:
                            cmds.append(
                                DeviceCommand(
                                    device_name=item.device,
                                    action=act,
                                    hvac_mode=item.hvac_mode,
                                    temperature=item.temperature,
                                    temp_delta=item.temp_delta,
                                    fan_mode=item.fan_mode,
                                    brightness_pct=item.brightness_pct,
                                    brightness_delta=item.brightness_delta,
                                    color_temp_kelvin=item.color_temp_kelvin,
                                    effect=item.effect,
                                )
                            )
                    if cmds:
                        resp = self._exec_commands(cmds, catalog, dry_run=dry_run)
                        return RouteResponse(resp.ok, f"{tag}\n{resp.reply_text}")

        return RouteResponse(
            False,
            f"未识别控灯指令：{text}\n发送「帮助」查看支持的模式与控制指令。",
        )

    def _manual_set_member(
        self,
        catalog: DeviceCatalog,
        member_name: str,
        target_state: str,
        dry_run: bool = False,
    ) -> RouteResponse:
        decision = self._household.update_member(
            members=catalog.members,
            user=member_name,
            target_state="HOME" if target_state == "HOME" else "AWAY",
            distance_m=None,
            source="manual",
            persist=not dry_run,
        )
        if decision.trigger_mode:
            result = self._ha.run_mode(catalog, decision.trigger_mode, dry_run=dry_run)
            return RouteResponse(result.all_ok, f"{decision.summary}\n{result.format_summary()}")
        return RouteResponse(True, decision.summary)

    @staticmethod
    def _normalize_action(token: str) -> ActionType | None:
        t = token.strip().lower()
        if t in ("on", "开", "打开", "开启", "开一下"):
            return "on"
        if t in ("off", "关", "关闭", "关掉", "关了", "关一下"):
            return "off"
        if t in ("toggle", "切换"):
            return "toggle"
        return None

    def _exec_mode(
        self,
        mode_name: str,
        catalog: DeviceCatalog,
        dry_run: bool = False,
    ) -> RouteResponse:
        resolved = catalog.resolve_mode_name(mode_name)
        if not resolved:
            available = "、".join(catalog.modes.keys()) or "无"
            return RouteResponse(False, f"未找到模式 `{mode_name}`。当前可用模式：{available}")
        result = self._ha.run_mode(catalog, resolved, dry_run=dry_run)
        return RouteResponse(result.all_ok, result.format_summary())

    def _exec_devices(
        self,
        names: list[str],
        action: ActionType,
        catalog: DeviceCatalog,
        dry_run: bool = False,
    ) -> RouteResponse:
        return self._exec_commands([DeviceCommand(device_name=n, action=action) for n in names], catalog, dry_run=dry_run)

    def _exec_commands(
        self,
        commands: list[DeviceCommand],
        catalog: DeviceCatalog,
        dry_run: bool = False,
    ) -> RouteResponse:
        """执行一组高自由度设备指令（支持开关、调温/模式/风速、调亮度/色温/情景），附带闭环验真与告警。"""
        prefix = "[演练] " if dry_run else ""
        results = self._ha.execute_commands_verified(catalog, commands, dry_run=dry_run)

        lines = [f"{prefix}设备控制结果："]
        failed_names: list[str] = []
        all_ok = True
        for res in results:
            act_label = {"on": "打开", "off": "关闭", "toggle": "切换"}.get(res.action, res.action)
            all_ok = all_ok and res.ok
            icon = "✅" if res.ok else "❌"
            if not res.ok:
                failed_names.append(res.device_name)
            lines.append(f"- {icon} {act_label} {res.device_name}（{res.detail}）")
        if failed_names:
            lines.append(
                f"⚠️ 告警：有 {len(failed_names)} 个设备未确认执行成功（{'、'.join(failed_names)}），请检查或手动处理！"
            )
        return RouteResponse(all_ok, "\n".join(lines))

    def _exec_mixed_actions(
        self,
        actions: list[tuple[str, ActionType]],
        catalog: DeviceCatalog,
        dry_run: bool = False,
    ) -> RouteResponse:
        return self._exec_commands([DeviceCommand(device_name=n, action=a) for n, a in actions], catalog, dry_run=dry_run)

    def _reload_integrations(self, catalog: DeviceCatalog, dry_run: bool = False) -> RouteResponse:
        """手动热重载 Home Assistant 中的米家与华为路由器集成（解决断网后假离线卡死）。"""
        if dry_run:
            return RouteResponse(True, "[演练] 将热重载 xiaomi_home 与 huawei_router 集成并刷新全屋设备状态。")

        reloaded_parts: list[str] = []
        first_device_eid = next(iter(catalog.devices.values()), "")
        if first_device_eid:
            ok_mi = self._ha.reload_integration_for_entity(
                first_device_eid,
                group_key="xiaomi_home",
                cooldown_seconds=0,
                wait_seconds=5.0,
                force=True,
            )
            reloaded_parts.append(f"米家集成（xiaomi_home）：{'✅ 已热重载' if ok_mi else '❌ 重载失败'}")

        first_router_eid = next(iter(catalog.router_trackers.values()), "")
        if first_router_eid:
            ok_hw = self._ha.reload_integration_for_entity(
                first_router_eid,
                group_key="huawei_router",
                cooldown_seconds=0,
                wait_seconds=3.0,
                force=True,
            )
            reloaded_parts.append(f"华为路由器集成（huawei_router）：{'✅ 已热重载' if ok_hw else '❌ 重载失败'}")

        status_resp = self._query_status(catalog)
        header = "🔄 集成热重载完成：\n" + "\n".join(f"- {p}" for p in reloaded_parts)
        return RouteResponse(status_resp.ok, f"{header}\n\n{status_resp.reply_text}")

    def _query_status(self, catalog: DeviceCatalog) -> RouteResponse:
        try:
            rows = self._ha.get_device_statuses(catalog)
        except Exception as exc:
            return RouteResponse(False, f"查询设备状态失败：{exc}")
        lines = ["💡 当前设备状态："]
        for row in rows:
            icon = "🟢" if row["state"] not in ("off", "unavailable", "missing", "unknown") else "⚫"
            lines.append(f"- {icon} {row['name']}：{row['label']}")
        return RouteResponse(True, "\n".join(lines))

    @staticmethod
    def _format_catalog(catalog: DeviceCatalog) -> str:
        lines = ["📋 当前已配置的模式："]
        for m_name, mode in catalog.modes.items():
            on_str = "、".join(mode.turn_on) or "无"
            off_str = "、".join(mode.turn_off) or "无"
            sunset_tag = " [仅日落后开]" if mode.only_after_sunset else ""
            lines.append(f"- {m_name}{sunset_tag}：开[{on_str}] / 关[{off_str}]")
        lines.append("\n👥 已登记家庭成员：")
        lines.append("、".join(catalog.members) or "未配置（单人直触发模式）")
        lines.append("\n🔌 当前已配置的设备别名：")
        lines.append("、".join(catalog.devices.keys()) or "无")
        if catalog.warnings:
            lines.append("\n⚠️ 配置告警：")
            lines.extend(f"- {w}" for w in catalog.warnings)
        return "\n".join(lines)

    @staticmethod
    def _format_help(catalog: DeviceCatalog) -> str:
        mode_names = " / ".join(catalog.modes.keys()) or "leave_home / arrive_home"
        members = "、".join(catalog.members) or "未配置"
        return (
            "🤖 智能家居控制助手指令说明：\n"
            "1. 高自由度语音/口语直控（支持全部 10 台设备，含电梯与晒龟灯）：\n"
            "   - 全屋开关：「把空调也关掉」「我要睡觉了，把空调和灯都关」「除了书房灯其他灯都关了」\n"
            "   - 空调精细调节：「客厅空调制冷25度」「主卧空调制热28度低风」「空调调低两度」\n"
            "   - 灯光精细调节：「客厅灯调暗一点」「书房灯阅读模式」「主卧灯暖光亮度40%」「主卧灯月光模式」\n"
            "   - 电梯 & 晒龟灯：「叫电梯」「呼梯」「关电梯」「开晒龟灯」「给乌龟开灯」「关乌龟灯」\n"
            "2. 手动触发模式：发送「离家」「回家」或「模式 <模式名>」\n"
            f"   当前模式：{mode_names}（自动离家/回家绝不碰电梯与晒龟灯）\n"
            "3. 查询设备状态（含空调温度/风速、灯光亮度）：发送「状态」；断网恢复急救发送「恢复设备」\n"
            f"4. 多成员家庭状态（当前成员：{members}）：\n"
            "   发送「家庭」「校准」查看谁在家/Wi-Fi在线；「设为在家/离家 <成员>」手动修正\n"
            "5. 查看设备与模式清单：发送「列表」"
        )
