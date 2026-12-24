"""轻量级本地 Ollama 高自由度口语语义理解模块（默认使用 qwen3.5:4b，关闭思考链直出 JSON）。"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

import requests

from config import DeviceCatalog
from ha_client import VALID_FAN_MODES, VALID_HVAC_MODES, VALID_LIGHT_EFFECTS

logger = logging.getLogger("remote_lamp.llm")

ELEVATOR_KEYWORDS = ("电梯", "呼梯", "叫梯", "下楼", "上楼", "电替", "地体", "全屋所有", "全部都")
TURTLE_KEYWORDS = ("晒龟", "乌龟", "龟灯", "龟", "晒背", "阳台", "晒归", "乌归", "全屋所有", "全部都")


@dataclass(frozen=True)
class LLMIntentAction:
    device: str
    action: str  # "on" | "off" | "toggle" | "set"
    hvac_mode: str | None = None
    temperature: int | None = None
    temp_delta: int | None = None
    fan_mode: str | None = None
    brightness_pct: int | None = None
    brightness_delta: int | None = None
    color_temp_kelvin: int | None = None
    effect: str | None = None


@dataclass(frozen=True)
class LLMIntentResult:
    intent: str  # "control" | "mode" | "status" | "household" | "unknown"
    mode: str | None = None
    actions: tuple[LLMIntentAction, ...] = ()
    reason: str = ""
    elapsed_seconds: float = 0.0


def _opt_int(value: Any, min_val: int, max_val: int) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        iv = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return max(min_val, min(max_val, iv))


class LocalLLMIntentParser:
    """当规则引擎未能直接命中复杂口语、排除句式或组合调节时，调用本地轻量模型做高自由度语义解析。"""

    def __init__(
        self,
        ollama_url: str = "http://127.0.0.1:11434",
        model: str = "qwen3.5:4b",
        enabled: bool = True,
        timeout: float = 20.0,
    ) -> None:
        self._url = ollama_url.rstrip("/")
        self._model = model
        self._enabled = enabled
        self._timeout = timeout

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def model(self) -> str:
        return self._model

    def parse(self, utterance: str, catalog: DeviceCatalog) -> LLMIntentResult | None:
        if not self._enabled or not utterance.strip():
            return None

        device_names = list(catalog.devices.keys())
        mode_names = list(catalog.modes.keys())

        system_prompt = (
            "你是家庭全屋智能语音指令解析器。请将用户的一句中文口语严格解析为 JSON，禁止输出多余解释。\n"
            f"可用设备列表（共 {len(device_names)} 台）：{json.dumps(device_names, ensure_ascii=False)}\n"
            f"可用模式列表：{json.dumps(mode_names, ensure_ascii=False)}\n"
            "【设备能力与映射规则】\n"
            "1. 照明灯（4 盏）：客厅大灯、主卧灯、书房灯、衣帽间灯。支持 action=on/off/toggle/set，以及可选参数：\n"
            "   - brightness_pct (1~100整数)、brightness_delta (+25调亮/-25调暗)\n"
            "   - color_temp_kelvin (3000暖光~5700白光，中性光4200)\n"
            "   - effect 仅限：Auto / 阅读 / 月光 / 电视 / 温馨 / 冬暖 / 夏凉\n"
            "2. 空调（4 台）：客厅空调、主卧空调、书房空调、衣帽间空调。支持 action=on/off/toggle/set，以及可选参数：\n"
            "   - hvac_mode 仅限：cool(制冷) / heat(制热) / dry(除湿) / fan_only(送风)\n"
            "   - temperature (16~30整数)、temp_delta (+N调高/-N调低)\n"
            "   - fan_mode 仅限：低风 / 中风 / 高风 / 自动\n"
            "3. 语音高自由度专属设备（2 台）：\n"
            "   - 「电梯」：提到叫电梯/按电梯/呼梯/开电梯/要下楼叫梯 -> action=on；关电梯/停电梯 -> action=off。\n"
            "   - 「晒龟灯」：提到晒龟灯/乌龟灯/龟灯/乌龟晒背/阳台乌龟 -> action=on 或 off。\n"
            "【口语理解核心规则】\n"
            "4. 未指明具体房间时：单独说「空调/关空调」指全部 4 台空调；单独说「灯/关灯」指全部 4 盏照明灯；说「空调和灯/灯和空调」指 4 盏照明灯 + 4 台空调。\n"
            "5. 房间名必须严格对应（客厅/主卧或卧室/书房/衣帽间），支持排除句式（如「除了书房灯其他灯都关了」只输出其余 3 盏灯）。\n"
            "6. 未明确提到电梯或晒龟/乌龟时，常规「关所有灯/睡觉」不要顺带操作「电梯」和「晒龟灯」；若用户明确提到则直接操作。\n"
            "7. 容忍语音识别错别字或口吃（如「空空调」=空调、「晒归灯」=晒龟灯、「电替」=电梯）。\n"
            "8. 只要提到「睡/睡觉/睡了/晚安」（除非用户指明排除某设备），默认关闭全部 4 盏照明灯 + 4 台空调，绝不碰晒龟灯和电梯。\n"
            "9. intent 为 \"control\" 时 mode 必须为 null；仅明确要求执行离家/回家模式时 intent 为 \"mode\"；闲聊或无关话语 intent 为 \"unknown\" 且 actions 为 []。\n"
            "10. device 必须严格使用可用设备列表中的完整原名；若用户提到温度/制热制冷/风速/亮度/色温/情景模式，必须在对应 action 中填上具体参数字段（不要遗漏）。\n"
            "输出示例：\n"
            "输入「客厅有点冷，开27度制热低风」-> "
            '{"intent":"control","mode":null,"actions":[{"device":"客厅空调","action":"on","hvac_mode":"heat","temperature":27,"fan_mode":"低风"}],"reason":"客厅空调制热27度低风"}\n'
            "只输出符合以下结构的 JSON：\n"
            '{"intent":"control|mode|status|household|unknown","mode":null,"actions":[{"device":"设备原名","action":"on|off|toggle|set"}],"reason":"简短中文原因"}'
        )

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": utterance.strip()},
            ],
            "stream": False,
            "think": False,
            "format": "json",
            "keep_alive": "60m",
            "options": {
                "temperature": 0,
                "num_predict": 480,
            },
        }

        t0 = time.monotonic()
        try:
            resp = requests.post(
                f"{self._url}/api/chat",
                json=payload,
                timeout=self._timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            raw_content = ((data.get("message") or {}).get("content") or "").strip()
            parsed = json.loads(raw_content)
            if not isinstance(parsed, dict):
                return None
        except Exception as exc:
            logger.warning("本地 Ollama 意图解析失败 (%s): %s", self._model, exc)
            return None

        elapsed = time.monotonic() - t0
        intent = str(parsed.get("intent", "unknown")).strip().lower()
        mode_raw = parsed.get("mode")
        mode_val = str(mode_raw).strip() if mode_raw else None

        # 安全校验：过滤幻觉设备；电梯与晒龟灯在语音提到对应词时完全放行，未提及时防误触
        allow_elevator = any(k in utterance for k in ELEVATOR_KEYWORDS)
        allow_turtle = any(k in utterance for k in TURTLE_KEYWORDS)

        valid_actions: list[LLMIntentAction] = []
        for item in parsed.get("actions") or []:
            if not isinstance(item, dict):
                continue
            dev = str(item.get("device", "")).strip()
            act = str(item.get("action", "")).strip().lower()
            if dev not in catalog.devices or act not in ("on", "off", "toggle", "set"):
                continue
            if dev == "晒龟灯" and not allow_turtle:
                continue
            if dev == "电梯" and not allow_elevator:
                continue

            hvac_raw = str(item.get("hvac_mode") or "").strip().lower()
            hvac_mode = hvac_raw if hvac_raw in VALID_HVAC_MODES else None
            fan_raw = str(item.get("fan_mode") or "").strip()
            fan_mode = fan_raw if fan_raw in VALID_FAN_MODES else None
            eff_raw = str(item.get("effect") or "").strip()
            effect = eff_raw if eff_raw in VALID_LIGHT_EFFECTS else None

            temperature = _opt_int(item.get("temperature"), 16, 30)
            temp_delta = _opt_int(item.get("temp_delta"), -10, 10)
            brightness_pct = _opt_int(item.get("brightness_pct"), 1, 100)
            brightness_delta = _opt_int(item.get("brightness_delta"), -90, 90)
            color_temp_kelvin = _opt_int(item.get("color_temp_kelvin"), 3000, 5700)

            valid_actions.append(
                LLMIntentAction(
                    device=dev,
                    action=act,
                    hvac_mode=hvac_mode,
                    temperature=temperature,
                    temp_delta=temp_delta,
                    fan_mode=fan_mode,
                    brightness_pct=brightness_pct,
                    brightness_delta=brightness_delta,
                    color_temp_kelvin=color_temp_kelvin,
                    effect=effect,
                )
            )

        return LLMIntentResult(
            intent=intent,
            mode=mode_val,
            actions=tuple(valid_actions),
            reason=str(parsed.get("reason", "")).strip(),
            elapsed_seconds=elapsed,
        )
