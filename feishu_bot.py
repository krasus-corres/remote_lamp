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
        self._network_recovered_event = threading.Event()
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
        """轻量轮询私人群最新消息，捕获自定义 Webhook 机器人发送的地理围栏触发指令（内置断网退避与恢复触发）。"""
        chat_id = self.settings.feishu_group_chat_id
        interval = max(1.0, self.settings.feishu_poll_interval_seconds)
        logger.info("已启动私人群 Webhook 轮询通道: chat_id=%s, interval=%.1fs", chat_id, interval)
        consecutive_errors = 0

        while not self._stop_event.is_set():
            wait_sec = interval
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
                    consecutive_errors += 1
                    logger.warning("轮询群消息失败 (连续第%d次): code=%s msg=%s", consecutive_errors, resp.code, resp.msg)
                    wait_sec = min(30.0, interval * (2 ** min(consecutive_errors - 1, 3)))
                else:
                    if consecutive_errors >= 3:
                        logger.info("🌐 检测到外网连接已从断网中恢复（此前连续失败 %d 次），通知看门狗立即核验 HA 集成", consecutive_errors)
                        self._network_recovered_event.set()
                    consecutive_errors = 0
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
            except Exception as exc:
                consecutive_errors += 1
                wait_sec = min(60.0, interval * (2 ** min(consecutive_errors - 1, 5)))
                if consecutive_errors == 1 or consecutive_errors % 60 == 0:
                    logger.warning(
                        "轮询私人群网络异常 (连续第%d次，%.0fs后重试): %s",
                        consecutive_errors,
                        wait_sec,
                        type(exc).__name__,
                    )

            self._stop_event.wait(wait_sec)

    def _integration_watchdog_loop(self) -> None:
        """Home Assistant 集成自愈看门狗：
        1. 检测到断网刚恢复（network_recovered_event）时，等待 15s 后检查是否有设备/路由器仍卡在 unavailable，
           若有则原地热重载 xiaomi_home / huawei_router；
        2. 日常每 60s 轻检一次：若任意配置米家设备或全部路由器追踪实体连续 unavailable >= 3 分钟，
           自动原地热重载对应集成（全局冷却 4 小时 = 14400s，断网期间不频繁重试，保证以天为单位稳妥自愈）。
        """
        logger.info("已启动 Home Assistant 集成断网自愈看门狗线程（假离线自动热重载，冷却 4 小时）")
        xiaomi_offline_since = 0.0
        router_offline_since = 0.0
        watchdog_cooldown_sec = 4 * 3600.0

        while not self._stop_event.is_set():
            recovered_now = self._network_recovered_event.is_set()
            if recovered_now:
                self._network_recovered_event.clear()
                # 给路由器与米家云 15 秒自然重连窗口，若仍未恢复再出手热重载
                if self._stop_event.wait(15):
                    break

            try:
                catalog = self.catalog_loader.get()
                states = self.ha_client.get_states_map()
                now = time.monotonic()

                # 1. 检查米家设备（xiaomi_home）是否出现假离线
                offline_devices = [
                    (name, eid)
                    for name, eid in catalog.devices.items()
                    if str((states.get(eid) or {}).get("state", "missing")).strip().lower()
                    in ("unavailable", "unknown", "missing")
                ]
                if offline_devices:
                    if xiaomi_offline_since <= 0:
                        xiaomi_offline_since = now
                    offline_secs = now - xiaomi_offline_since
                    if recovered_now or offline_secs >= 180.0:
                        names_str = "、".join(n for n, _ in offline_devices)
                        reloaded = self.ha_client.reload_integration_for_entity(
                            offline_devices[0][1],
                            group_key="xiaomi_home",
                            cooldown_seconds=watchdog_cooldown_sec,
                            wait_seconds=5.0,
                        )
                        if reloaded:
                            after_states = self.ha_client.get_states_map()
                            still_off = [
                                n
                                for n, eid in offline_devices
                                if str((after_states.get(eid) or {}).get("state", "missing")).strip().lower()
                                in ("unavailable", "unknown", "missing")
                            ]
                            if not still_off:
                                logger.info("✅ 自动热重载 xiaomi_home 成功，此前离线设备（%s）已全部恢复在线！", names_str)
                                xiaomi_offline_since = 0.0
                            else:
                                logger.warning("自动热重载 xiaomi_home 后仍有离线设备：%s（4小时冷却后再试）", "、".join(still_off))
                else:
                    xiaomi_offline_since = 0.0

                # 2. 检查华为路由器追踪实体（huawei_router）是否集体 unavailable
                if catalog.router_trackers:
                    router_eids = list(catalog.router_trackers.values())
                    all_router_off = all(
                        str((states.get(eid) or {}).get("state", "missing")).strip().lower()
                        in ("unavailable", "unknown", "missing")
                        for eid in router_eids
                    )
                    if all_router_off:
                        if router_offline_since <= 0:
                            router_offline_since = now
                        offline_secs = now - router_offline_since
                        if recovered_now or offline_secs >= 180.0:
                            reloaded = self.ha_client.reload_integration_for_entity(
                                router_eids[0],
                                group_key="huawei_router",
                                cooldown_seconds=watchdog_cooldown_sec,
                                wait_seconds=5.0,
                            )
                            if reloaded:
                                logger.info("已触发 huawei_router 集成热重载（4小时冷却）")
                                router_offline_since = 0.0
                    else:
                        router_offline_since = 0.0
            except Exception as exc:
                logger.warning("HA 集成自愈看门狗检查异常: %s", type(exc).__name__)

            # 等待 60 秒或被断网恢复事件提前唤醒
            for _ in range(12):
                if self._stop_event.is_set() or self._network_recovered_event.is_set():
                    break
                self._stop_event.wait(5)

    def _poll_lan_presence_loop(self) -> None:
        """家庭存在感知后台双引擎巡检：
        - 优先引擎（权威）：若 devices.yaml 配置了华为路由器 router_trackers，每 15 秒读取 HA 路由器真实 Wi-Fi 关联状态：
          * 手机息屏依然 home（0 误判），路由器重启 unavailable 自动跳过；
          * 家里无人时任意人变为 home -> 15 秒内自动开客厅大灯；
          * 全部成员均真实断连 not_home 超过宽限期（默认 5 分钟）-> 自动触发 leave_home 关全屋灯+空调并播报飞书。
        - 备用引擎（未配置 router_trackers 时）：仅用局域网 IP 探测做「无人时连 Wi-Fi 自动回家开灯」与「在线自愈校准」，
          不单凭 ping 离线直接关灯（防手机息屏休眠误关）。
        """
        logger.info("已启动家庭存在感知后台巡检线程（优先使用华为路由器权威追踪，未配置时自动降级为 Wi-Fi 回家快检）")
        while not self._stop_event.is_set():
            wait_sec = 15
            try:
                catalog = self.catalog_loader.get()
                if catalog.router_trackers:
                    router_states = self.ha_client.get_router_tracker_states(
                        catalog.router_trackers,
                        list(catalog.members),
                    )
                    all_away_now = False
                    if router_states:
                        outcome = self.household.sync_router_trackers(
                            catalog.members,
                            router_states,
                            offline_grace_seconds=catalog.router_offline_grace_seconds,
                            persist=True,
                        )
                        all_away_now = outcome.all_away
                        for line in outcome.logs:
                            logger.info("%s", line)
                        if outcome.trigger_mode == "arrive_home":
                            res = self.ha_client.run_mode(catalog, "arrive_home", dry_run=False)
                            msg = f"{outcome.notify_text}\n{res.format_summary()}"
                            logger.info("华为路由器触发回家模式完成 ok=%s", res.all_ok)
                            self._send_group_text(msg)
                        elif outcome.trigger_mode == "leave_home":
                            res = self.ha_client.run_mode(catalog, "leave_home", dry_run=False)
                            msg = f"{outcome.notify_text}\n{res.format_summary()}"
                            logger.info("华为路由器兜底触发离家模式完成 ok=%s", res.all_ok)
                            self._send_group_text(msg)

                    # 家里全员无人时，叠加 10 秒局域网 IP 回家快检（绕过路由器插件 30~60s 刷新延迟；仅用于开灯，绝不用于关灯）
                    if all_away_now:
                        effective_lan = self.household.get_effective_lan_devices(catalog.lan_devices)
                        if effective_lan:
                            fast_probe = probe_members_lan(effective_lan, list(catalog.members), aggressive=False)
                            online_only = {k: True for k, v in fast_probe.items() if v is True}
                            if online_only:
                                fast_out = self.household.sync_lan_background(
                                    catalog.members,
                                    online_only,
                                    offline_grace_seconds=catalog.lan_offline_grace_seconds,
                                    persist=True,
                                )
                                for line in fast_out.logs:
                                    logger.info("%s", line)
                                if fast_out.trigger_mode == "arrive_home":
                                    res = self.ha_client.run_mode(catalog, "arrive_home", dry_run=False)
                                    msg = f"{fast_out.notify_text}\n{res.format_summary()}"
                                    logger.info("局域网快检触发回家模式完成 ok=%s", res.all_ok)
                                    self._send_group_text(msg)
                                    all_away_now = False

                    # 在家时 2 分钟（120s）轻量轮询省算力（不做 ping）；全员离家时 10s 快检迎接回家
                    wait_sec = 10 if all_away_now else 120
                else:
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

                            wait_sec = 10 if outcome.all_away else base_interval
                    else:
                        wait_sec = base_interval
            except Exception:
                logger.exception("家庭存在感知巡检异常")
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

        watchdog = threading.Thread(
            target=self._integration_watchdog_loop,
            name="ha-integration-watchdog",
            daemon=True,
        )
        watchdog.start()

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
