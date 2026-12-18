"""飞书自建应用长连接（WebSocket）常驻监听服务。

无需公网 IP 或内网穿透，通过 lark-oapi 官方 ws.Client 接收消息事件，
执行 Home Assistant 控制并将结果回复到对应飞书会话。
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageResourceRequest,
    ListMessageRequest,
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

from command_router import CommandRouter
from config import HotReloadCatalog, load_settings
from ha_client import HomeAssistantClient
from household import HouseholdStateManager
from lan_presence import probe_members_lan
from llm_intent import LocalLLMIntentParser
from voice_asr import LocalVoiceASR

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("remote_lamp.feishu")


class MessageDeduplicator:
    """线程安全的滑动窗口 message_id 去重器，防止飞书网络重推导致重复开关灯。"""

    def __init__(self, max_size: int = 500) -> None:
        self._max_size = max_size
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def is_duplicate(self, message_id: str) -> bool:
        if not message_id:
            return False
        with self._lock:
            if message_id in self._seen:
                return True
            self._seen[message_id] = None
            while len(self._seen) > self._max_size:
                self._seen.popitem(last=False)
            return False


class FeishuLampBot:
    def __init__(self) -> None:
        self.settings = load_settings()
        if not self.settings.has_ha_token:
            raise RuntimeError("未配置 HA_TOKEN，请先在 .env 中填入 Home Assistant 长期访问令牌。")
        if not self.settings.has_feishu_credentials:
            raise RuntimeError(
                "未配置 REMOTE_LAMP_FEISHU_APP_ID / REMOTE_LAMP_FEISHU_APP_SECRET，请先在 .env 中填入本项目专用飞书自建应用凭证后再启动长连接服务。"
            )

        self.ha_client = HomeAssistantClient(self.settings)
        self.catalog_loader = HotReloadCatalog(self.settings.devices_path)
        self.household = HouseholdStateManager(self.settings.household_state_path)
        self.llm_parser = LocalLLMIntentParser(
            ollama_url=self.settings.ollama_url,
            model=self.settings.ollama_model,
            enabled=self.settings.ollama_enabled,
            timeout=self.settings.ollama_timeout,
        )
        self.voice_asr = LocalVoiceASR(
            model_dir=self.settings.asr_model_dir,
            cache_dir=self.settings.voice_cache_dir,
            retention_days=self.settings.voice_retention_days,
        )
        self.router = CommandRouter(
            ha_client=self.ha_client,
            catalog_loader=self.catalog_loader,
            geofence_cooldown_seconds=self.settings.geofence_cooldown_seconds,
            household_manager=self.household,
            llm_parser=self.llm_parser,
        )
        self.dedup = MessageDeduplicator()
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ha-worker")
        self._stop_event = threading.Event()
        # 只处理服务启动之后的新群消息，避免重启时误执行历史指令
        self._start_ts_ms = int(time.time() * 1000)

        self.api_client = (
            lark.Client.builder()
            .app_id(self.settings.feishu_app_id)
            .app_secret(self.settings.feishu_app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    @staticmethod
    def _extract_text(message_type: str, content_json: str) -> str:
        if message_type != "text":
            return ""
        try:
            data = json.loads(content_json or "{}")
        except json.JSONDecodeError:
            return ""
        return str(data.get("text", "")).strip()

    def _reply_text(self, message_id: str, text: str) -> None:
        if not message_id:
            return
        body = (
            ReplyMessageRequestBody.builder()
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .msg_type("text")
            .build()
        )
        req = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        try:
            resp = self.api_client.im.v1.message.reply(req)
            if not resp.success():
                logger.warning("回复飞书消息失败: code=%s msg=%s", resp.code, resp.msg)
        except Exception:
            logger.exception("调用飞书回复接口异常")

    def _send_group_text(self, text: str) -> None:
        """主动向私人群发送通知（用于纯局域网 Wi-Fi 触发自动离家/回家时播报）。"""
        chat_id = self.settings.feishu_group_chat_id
        if not chat_id or not text:
            return
        body = (
            CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        req = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
        try:
            resp = self.api_client.im.v1.message.create(req)
            if not resp.success():
                logger.warning("主动推送飞书群消息失败: code=%s msg=%s", resp.code, resp.msg)
        except Exception:
            logger.exception("调用飞书群发接口异常")

    @staticmethod
    def _is_sleep_hours(now_dt: datetime | None = None) -> bool:
        """判断当前是否处于深夜睡眠保护时段（23:30 ~ 07:00）。"""
        dt = now_dt or datetime.now()
        hm = dt.hour * 60 + dt.minute
        return hm >= (23 * 60 + 30) or hm < (7 * 60)

    @staticmethod
    def _extract_audio_file_key(content_json: str) -> str:
        try:
            data = json.loads(content_json or "{}")
        except json.JSONDecodeError:
            return ""
        return str(data.get("file_key", "")).strip()

    def _download_message_audio(self, message_id: str, file_key: str) -> bytes:
        req = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(file_key)
            .type("file")
            .build()
        )
        resp = self.api_client.im.v1.message_resource.get(req)
        if not resp.success():
            raise RuntimeError(f"下载飞书语音失败: code={resp.code} msg={resp.msg}")
        file_obj = getattr(resp, "file", None)
        if file_obj is None:
            raise RuntimeError("飞书语音响应缺少文件流")
        return file_obj.read()

    def _process_event_async(self, message_id: str, text: str, allow_llm: bool = False) -> None:
        logger.info("处理指令 message_id=%s text=%s", message_id, text)
        try:
            res = self.router.handle_message(text, allow_llm=allow_llm)
            logger.info("指令执行完成 ok=%s ignored=%s", res.ok, res.ignored)
            if not res.ignored:
                self._reply_text(message_id, res.reply_text)
        except Exception as exc:
            logger.exception("处理指令时发生未捕获异常")
            self._reply_text(message_id, f"❌ 执行指令时发生异常：{type(exc).__name__}")

    def _process_audio_async(self, message_id: str, file_key: str) -> None:
        logger.info("收到飞书语音消息 message_id=%s file_key=%s", message_id, file_key)
        try:
            audio_bytes = self._download_message_audio(message_id, file_key)
            saved_path = self.voice_asr.save_raw_audio(audio_bytes, message_id, suffix=".opus")
            text, asr_sec = self.voice_asr.transcribe_file(saved_path)
            logger.info("语音识别完成 (%.2fs): %s", asr_sec, text)
            if not text:
                self._reply_text(message_id, "🎤 未能从语音中识别出有效内容，请靠近麦克风再试一次。")
                return
            res = self.router.handle_message(text, allow_llm=True)
            reply = f"🎤 语音识别：「{text}」（ASR {asr_sec:.2f}s）\n{res.reply_text}"
            self._reply_text(message_id, reply)
        except Exception as exc:
            logger.exception("处理语音指令时发生异常")
            self._reply_text(message_id, f"❌ 处理语音指令失败：{exc}")

    def _on_message_receive(self, data: P2ImMessageReceiveV1) -> None:
        event = getattr(data, "event", None)
        message = getattr(event, "message", None)
        if not message:
            return

        message_id = getattr(message, "message_id", "") or ""
        if self.dedup.is_duplicate(message_id):
            logger.debug("忽略重复消息 message_id=%s", message_id)
            return

        msg_type = getattr(message, "message_type", "") or ""
        content = getattr(message, "content", "") or ""

        if msg_type == "audio":
            file_key = self._extract_audio_file_key(content)
            if file_key:
                self.executor.submit(self._process_audio_async, message_id, file_key)
            return

        text = self._extract_text(msg_type, content)
        if not text:
            logger.debug("忽略非文本/非语音或空消息 message_id=%s type=%s", message_id, msg_type)
            return

        # 立即投递后台线程池，避免阻塞长连接事件回调（文字口语也支持轻量 LLM 兜底）
        self.executor.submit(self._process_event_async, message_id, text, True)

    def _poll_group_webhook_loop(self) -> None:
        """轻量轮询私人群最新消息，捕获自定义 Webhook 机器人发送的地理围栏触发指令。"""
        chat_id = self.settings.feishu_group_chat_id
        interval = max(1.0, self.settings.feishu_poll_interval_seconds)
        logger.info("已启动私人群 Webhook 轮询通道: chat_id=%s, interval=%.1fs", chat_id, interval)

        while not self._stop_event.is_set():
            try:
                req = (
                    ListMessageRequest.builder()
                    .container_id_type("chat")
                    .container_id(chat_id)
                    .sort_type("ByCreateTimeDesc")
                    .page_size(5)
                    .build()
                )
                resp = self.api_client.im.v1.message.list(req)
                if not resp.success():
                    logger.warning("轮询群消息失败: code=%s msg=%s", resp.code, resp.msg)
                else:
                    items = list((resp.data.items if resp.data and resp.data.items else []))
                    # 反转为时间正序处理
                    for item in reversed(items):
                        create_ms = int(getattr(item, "create_time", "0") or "0")
                        if create_ms < self._start_ts_ms:
                            continue
                        sender = getattr(item, "sender", None)
                        sender_type = getattr(sender, "sender_type", "") if sender else ""
                        sender_id = getattr(sender, "id", "") if sender else ""
                        # 仅处理其他 app（自定义 Webhook 机器人）发出的消息，排除自身回复和已由 WS 处理的用户消息
                        if sender_type != "app" or sender_id == self.settings.feishu_app_id:
                            continue

                        msg_id = getattr(item, "message_id", "") or ""
                        if self.dedup.is_duplicate(msg_id):
                            continue

                        msg_type = getattr(item, "msg_type", "") or ""
                        body = getattr(item, "body", None)
                        content = getattr(body, "content", "") if body else ""
                        text = self._extract_text(msg_type, content)
                        if not text:
                            continue

                        logger.info("轮询捕获 Webhook 指令 message_id=%s", msg_id)
                        self.executor.submit(self._process_event_async, msg_id, text)
            except Exception:
                logger.exception("轮询私人群消息时发生异常")

            self._stop_event.wait(interval)

    def _poll_lan_presence_loop(self) -> None:
        """家庭局域网 Wi-Fi 独立双引擎巡检：
        - 家里无人时每 10 秒快检一次，任意成员连上家 Wi-Fi 立刻自动触发 arrive_home 开客厅大灯；
        - 家里有人时每 30 秒巡检一次，若全员连续离线 >= 宽限期（默认 10 分钟），经强力复核确认后：
          * 白天（07:00~23:30）：自动触发 leave_home（关灯+关空调）并通知飞书群；
          * 深夜（23:30~07:00）：仅关闭还亮着的 4 盏照明灯（绝不关睡眠空调、不改 AWAY 防凌晨误开灯）。
        """
        logger.info("已启动家庭局域网 Wi-Fi 独立双引擎巡检线程（有人30s / 无人10s快检，支持自动回家与离线兜底离家）")
        last_night_lights_off_ts = 0.0
        while not self._stop_event.is_set():
            wait_sec = 30
            try:
                catalog = self.catalog_loader.get()
                base_interval = max(15, min(30, catalog.lan_poll_interval_seconds))
                effective_lan = self.household.get_effective_lan_devices(catalog.lan_devices)
                if effective_lan:
                    probe_res = probe_members_lan(effective_lan, list(catalog.members), aggressive=False)
                    if probe_res:
                        outcome = self.household.sync_lan_background(
                            catalog.members,
                            probe_res,
                            offline_grace_seconds=catalog.lan_offline_grace_seconds,
                            persist=True,
                        )
                        for line in outcome.logs:
                            logger.info("%s", line)

                        if outcome.trigger_mode == "arrive_home":
                            res = self.ha_client.run_mode(catalog, "arrive_home", dry_run=False)
                            msg = f"{outcome.notify_text}\n{res.format_summary()}"
                            logger.info("局域网 Wi-Fi 触发回家模式完成 ok=%s", res.all_ok)
                            self._send_group_text(msg)
                        elif outcome.need_leave_confirm:
                            is_sleep = self._is_sleep_hours()
                            # 深夜每 4 小时至多检查关一次遗留照明灯，避免循环干扰
                            if is_sleep and (time.time() - last_night_lights_off_ts) < 4 * 3600:
                                pass
                            else:
                                # 触发前必须对全员执行一轮强力 TCP+ICMP 复核，杜绝单次丢包误判
                                confirm_res = probe_members_lan(
                                    effective_lan,
                                    list(catalog.members),
                                    aggressive=True,
                                )
                                if confirm_res and all(confirm_res.get(m) is False for m in catalog.members):
                                    commit = self.household.commit_lan_all_offline_leave(
                                        catalog.members,
                                        is_sleep_hours=is_sleep,
                                        offline_grace_seconds=catalog.lan_offline_grace_seconds,
                                        persist=True,
                                    )
                                    for line in commit.logs:
                                        logger.info("%s", line)
                                    if commit.trigger_mode == "leave_home":
                                        res = self.ha_client.run_mode(catalog, "leave_home", dry_run=False)
                                        msg = f"{commit.notify_text}\n{res.format_summary()}"
                                        logger.info("局域网 Wi-Fi 兜底触发离家模式完成 ok=%s", res.all_ok)
                                        self._send_group_text(msg)
                                    elif commit.trigger_mode == "night_lights_off":
                                        last_night_lights_off_ts = time.time()
                                        # 仅关还亮着的照明灯（排除空调、晒龟灯、电梯），若全已关则静默不打扰
                                        light_names = [
                                            dev
                                            for dev in catalog.modes.get("leave_home").turn_off
                                            if catalog.devices.get(dev, "").startswith("light.")
                                        ] if "leave_home" in catalog.modes else []
                                        if light_names:
                                            states = self.ha_client.get_states_map()
                                            on_lights = [
                                                dev
                                                for dev in light_names
                                                if str((states.get(catalog.devices[dev]) or {}).get("state", "")).lower()
                                                == "on"
                                            ]
                                            if on_lights:
                                                results = self.ha_client.execute_actions_verified(
                                                    catalog,
                                                    [(d, "off") for d in on_lights],
                                                    dry_run=False,
                                                )
                                                lines = [commit.notify_text]
                                                for r in results:
                                                    icon = "✅" if r.ok else "❌"
                                                    lines.append(f"- {icon} 关闭 {r.device_name}（{r.detail}）")
                                                self._send_group_text("\n".join(lines))
                                else:
                                    # 强力复核发现有人在线，立刻把在线成员同步回 HOME
                                    recheck = self.household.sync_lan_background(
                                        catalog.members,
                                        confirm_res,
                                        offline_grace_seconds=catalog.lan_offline_grace_seconds,
                                        persist=True,
                                    )
                                    for line in recheck.logs:
                                        logger.info("%s", line)

                        wait_sec = 10 if outcome.all_away else base_interval
            except Exception:
                logger.exception("局域网 Wi-Fi 巡检异常")
            self._stop_event.wait(wait_sec)

    def start(self) -> None:
        ha_ok, ha_detail = self.ha_client.check_connection()
        if ha_ok:
            logger.info("Home Assistant 连通性检查通过: %s", ha_detail)
        else:
            logger.warning("Home Assistant 启动自检异常（仍继续监听）: %s", ha_detail)

        catalog = self.catalog_loader.get()
        self.voice_asr.cleanup_expired_audio()
        logger.info(
            "已加载设备 %d 个、模式 %d 个，语音缓存保留 %d 天，轻量口语模型=%s（enabled=%s）",
            len(catalog.devices),
            len(catalog.modes),
            self.settings.voice_retention_days,
            self.settings.ollama_model,
            self.settings.ollama_enabled,
        )
        for warning in catalog.warnings:
            logger.warning("配置告警: %s", warning)

        if self.settings.feishu_group_chat_id:
            poller = threading.Thread(
                target=self._poll_group_webhook_loop,
                name="feishu-group-poller",
                daemon=True,
            )
            poller.start()
        else:
            logger.info("未配置 REMOTE_LAMP_FEISHU_GROUP_CHAT_ID，仅启用 WebSocket 长连接模式。")

        lan_poller = threading.Thread(
            target=self._poll_lan_presence_loop,
            name="lan-presence-poller",
            daemon=True,
        )
        lan_poller.start()

        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._on_message_receive)
            .build()
        )
        ws_client = lark.ws.Client(
            app_id=self.settings.feishu_app_id,
            app_secret=self.settings.feishu_app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.INFO,
            auto_reconnect=True,
        )
        logger.info("正在建立飞书长连接（WebSocket）...")
        try:
            ws_client.start()
        finally:
            self._stop_event.set()


def main() -> int:
    try:
        bot = FeishuLampBot()
        bot.start()
        return 0
    except KeyboardInterrupt:
        logger.info("收到退出信号，服务已停止。")
        return 0
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
