"""家庭多成员在/离家聚合状态机（支持双人/多人 + Ubuntu 局域网 Wi-Fi 反向校准）。

核心规则：
- 离家关灯（AND）：只有所有登记成员都为 AWAY 时才触发 leave_home；
- 回家开灯（OR）：原本全员 AWAY（无人），首位成员变为 HOME 时触发 arrive_home；
- 局域网 Wi-Fi 定期巡检：探测到某人连上家里 Wi-Fi 时自动刷新在线时间戳并将漏报的 AWAY 校准为 HOME；
- 事件触发前强制校准：每次收到任意成员的离家/回家围栏事件前，先用局域网 Wi-Fi 强探测校准其他成员的真实在/离家状态，彻底杜绝历史遗留状态导致的联动失效。
"""

from __future__ import annotations

import ipaddress
import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

MemberZone = Literal["HOME", "AWAY", "UNKNOWN"]

ZONE_LABELS: dict[str, str] = {
    "HOME": "🏠 在家",
    "AWAY": "🚗 离家",
    "UNKNOWN": "❓ 未标定",
}


@dataclass(frozen=True)
class HouseholdDecision:
    trigger_mode: str | None  # "leave_home" | "arrive_home" | None
    summary: str
    silent: bool = False


@dataclass(frozen=True)
class LanBackgroundOutcome:
    """局域网 Wi-Fi 后台巡检结果（支持纯 Wi-Fi 自动回家开灯、白天全员离线兜底离家、深夜安全关灯）。"""

    logs: tuple[str, ...] = ()
    need_leave_confirm: bool = False
    trigger_mode: str | None = None  # "arrive_home" | "leave_home" | "night_lights_off" | None
    notify_text: str = ""
    all_away: bool = False


class HouseholdStateManager:
    """线程安全的家庭多成员状态持久化管理器。"""

    def __init__(self, state_path: Path) -> None:
        self._path = state_path
        self._lock = threading.Lock()
        self._records: dict[str, dict[str, object]] = self._load()

    def _load(self) -> dict[str, dict[str, object]]:
        if not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass
        return {}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._records, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    @staticmethod
    def _now_str() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _is_valid_private_ipv4(ip_str: str) -> bool:
        try:
            addr = ipaddress.IPv4Address(ip_str.strip())
        except ValueError:
            return False
        return bool(
            addr.is_private
            and not addr.is_loopback
            and not addr.is_link_local
            and not addr.is_unspecified
        )

    def _effective_lan_devices_unlocked(self, configured: dict[str, str] | None = None) -> dict[str, str]:
        merged: dict[str, str] = {}
        for name, rec in self._records.items():
            learned = str(rec.get("lan_ip") or "").strip()
            if learned and self._is_valid_private_ipv4(learned):
                merged[name] = learned
        if configured:
            for name, ip_str in configured.items():
                clean = str(ip_str or "").strip()
                if clean and self._is_valid_private_ipv4(clean):
                    merged[name] = clean
        return merged

    def get_effective_lan_devices(self, configured: dict[str, str] | None = None) -> dict[str, str]:
        """合并手机自动上报学习的局域网 IP 与 devices.yaml 手工配置（手工配置优先）。"""
        with self._lock:
            return self._effective_lan_devices_unlocked(configured)

    def learn_member_lan_ip(self, member: str, lan_ip: str, persist: bool = True) -> bool:
        """从手机在家上报的报文中自动学习并动态更新该成员的最新局域网 IP。"""
        clean = lan_ip.strip()
        if not member or not self._is_valid_private_ipv4(clean):
            return False
        now_ts = time.time()
        now_s = self._now_str()
        with self._lock:
            rec = dict(self._records.get(member) or {})
            rec["lan_ip"] = clean
            rec["lan_ip_updated_at"] = now_s
            rec["lan_online"] = True
            rec["last_lan_seen_ts"] = now_ts
            rec["last_lan_seen_at"] = now_s
            self._records[member] = rec
            if persist:
                self._save()
        return True

    def get_member_state(self, member: str) -> MemberZone:
        rec = self._records.get(member)
        if not rec:
            return "UNKNOWN"
        state = str(rec.get("state", "UNKNOWN"))
        if state in ("HOME", "AWAY"):
            return state  # type: ignore[return-value]
        return "UNKNOWN"

    def _parse_record_updated_ts(self, rec: dict[str, object]) -> float:
        raw_ts = rec.get("updated_ts")
        if isinstance(raw_ts, (int, float)):
            return float(raw_ts)
        updated_str = str(rec.get("updated_at") or "").strip()
        if updated_str:
            try:
                return datetime.strptime(updated_str, "%Y-%m-%d %H:%M:%S").timestamp()
            except ValueError:
                pass
        return 0.0

    def sync_lan_background(
        self,
        members: tuple[str, ...],
        probe_results: dict[str, bool],
        offline_grace_seconds: int = 600,
        persist: bool = True,
        now_ts: float | None = None,
    ) -> LanBackgroundOutcome:
        """后台巡检局域网结果：
        1. 任意成员连上家里 Wi-Fi：刷新在线时间并校准为 HOME；若家里原本全员 AWAY（无人），立即触发 arrive_home 开客厅大灯！
        2. 记录每次 Wi-Fi 上线/离线切换日志（含离线开始时间）。
        3. 若全部登记成员均参与探测且全部连续离线 >= offline_grace_seconds，返回 need_leave_confirm=True，
           由外层做一次强力复核后再决定触发离家模式（白天）或仅关照明灯（深夜防关空调/防半夜重连误开灯）。
        """
        ts = time.time() if now_ts is None else now_ts
        now_s = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        logs: list[str] = []
        tracked = list(members)

        with self._lock:
            changed_disk = False
            prev_states: dict[str, MemberZone] = {m: self.get_member_state(m) for m in tracked}
            was_all_away = bool(tracked) and all(prev_states[m] == "AWAY" for m in tracked)
            newly_arrived: list[str] = []

            for name, is_online in probe_results.items():
                rec = dict(self._records.get(name) or {})
                prev_state = self.get_member_state(name)
                prev_online = rec.get("lan_online")
                rec["lan_online"] = is_online
                rec["lan_checked_at"] = now_s

                if is_online:
                    if prev_online is False:
                        logs.append(f"📶 Wi-Fi上线：「{name}」已重新连上家里 Wi-Fi")
                    rec["last_lan_seen_ts"] = ts
                    rec["last_lan_seen_at"] = now_s
                    rec.pop("lan_offline_since_ts", None)
                    if prev_state != "HOME":
                        rec["state"] = "HOME"
                        rec["distance_m"] = 0
                        rec["source"] = "lan_wifi"
                        rec["updated_at"] = now_s
                        rec["updated_ts"] = ts
                        if rec.get("router_online") is not True:
                            rec["awaiting_router_arrival"] = True
                        newly_arrived.append(name)
                        logs.append(f"📶 局域网校准：「{name}」已连上家里 Wi-Fi，状态由 {prev_state} 校准为 在家")
                    changed_disk = True
                else:
                    if prev_online is not False:
                        rec["lan_offline_since_ts"] = ts
                        logs.append(f"📴 Wi-Fi离线：「{name}」已断开家里 Wi-Fi")
                        changed_disk = True
                    elif "lan_offline_since_ts" not in rec:
                        rec["lan_offline_since_ts"] = float(rec.get("last_lan_seen_ts") or ts)
                        changed_disk = True
                    elif "lan_checked_at" not in self._records.get(name, {}):
                        changed_disk = True

                self._records[name] = rec

            if changed_disk and persist:
                self._save()

            # 情况 1：家里原为全员无人，此刻检测到首位成员连上家里 Wi-Fi -> 立即触发回家模式！
            if was_all_away and newly_arrived:
                arriver = "、".join(newly_arrived)
                return LanBackgroundOutcome(
                    logs=tuple(logs),
                    trigger_mode="arrive_home",
                    notify_text=(
                        f"📶 局域网 Wi-Fi 检测到「{arriver}」已回到家\n"
                        f"🏠 家里原为无人状态，首位成员归来，自动触发回家模式！"
                    ),
                    all_away=False,
                )

            # 情况 2：检查是否全体登记成员均已连续离线 >= offline_grace_seconds（且当前家里仍有人）
            cur_states: dict[str, MemberZone] = {m: self.get_member_state(m) for m in tracked}
            all_away_now = bool(tracked) and all(cur_states[m] == "AWAY" for m in tracked)
            need_confirm = False
            if (
                tracked
                and not all_away_now
                and all(m in probe_results for m in tracked)
                and all(probe_results[m] is False for m in tracked)
            ):
                all_exceeded = True
                for m in tracked:
                    rec = self._records.get(m) or {}
                    last_seen = float(rec.get("last_lan_seen_ts") or 0.0)
                    offline_since = float(rec.get("lan_offline_since_ts") or 0.0)
                    ref_ts = last_seen if last_seen > 0 else offline_since
                    if ref_ts <= 0 or (ts - ref_ts) < offline_grace_seconds:
                        all_exceeded = False
                        break
                need_confirm = all_exceeded

            return LanBackgroundOutcome(
                logs=tuple(logs),
                need_leave_confirm=need_confirm,
                all_away=all_away_now,
            )

    def commit_lan_all_offline_leave(
        self,
        members: tuple[str, ...],
        is_sleep_hours: bool,
        offline_grace_seconds: int = 600,
        persist: bool = True,
        now_ts: float | None = None,
    ) -> LanBackgroundOutcome:
        """经强力复核确认全员均不在家 Wi-Fi 后，执行状态落盘与触发决策：
        - 白天（非睡眠时段）：将全员状态置为 AWAY，触发完整 leave_home（关灯+关空调）；
        - 深夜睡眠时段（23:30~07:00）：保持 HOME 不改状态（防止半夜手机醒来重连 Wi-Fi 误开客厅灯），
          触发 night_lights_off（仅关闭还亮着的照明灯，绝不关睡眠空调）。
        """
        ts = time.time() if now_ts is None else now_ts
        now_s = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        tracked = list(members)
        mins = max(1, int(offline_grace_seconds // 60))

        with self._lock:
            if not tracked:
                return LanBackgroundOutcome()

            if is_sleep_hours:
                return LanBackgroundOutcome(
                    logs=(f"🌙 深夜时段全员 Wi-Fi 离线超 {mins} 分钟，仅检查并关闭遗留照明灯（不关空调、不切离家状态）",),
                    trigger_mode="night_lights_off",
                    notify_text=(
                        f"🌙 深夜检测到全体成员（{'、'.join(tracked)}）Wi-Fi 已离线超 {mins} 分钟\n"
                        f"💡 为防影响睡眠空调与半夜误开灯，仅自动关闭仍开启的照明灯。"
                    ),
                    all_away=False,
                )

            for m in tracked:
                rec = dict(self._records.get(m) or {})
                rec["state"] = "AWAY"
                rec["source"] = "lan_wifi_away"
                rec["lan_online"] = False
                rec["updated_at"] = now_s
                rec["updated_ts"] = ts
                self._records[m] = rec
            if persist:
                self._save()

            return LanBackgroundOutcome(
                logs=(f"📶 局域网 Wi-Fi 兜底触发离家：全体成员（{'、'.join(tracked)}）已连续离线超 {mins} 分钟",),
                trigger_mode="leave_home",
                notify_text=(
                    f"📶 全体成员（{'、'.join(tracked)}）均已离开家庭 Wi-Fi 超过 {mins} 分钟（已强力复核确认）\n"
                    f"🏠 自动触发离家模式！"
                ),
                all_away=True,
            )

    def sync_router_trackers(
        self,
        members: tuple[str, ...],
        tracker_states: dict[str, bool | None],
        offline_grace_seconds: int = 300,
        persist: bool = True,
        now_ts: float | None = None,
    ) -> LanBackgroundOutcome:
        """权威华为路由器 device_tracker 后台状态融合（手机息屏依然 home，0 息屏误判）：
        - None（unavailable/unknown，如路由器重启）：跳过，绝不误判离家；
        - True（home）：刷新在线时间并校准为 HOME；若家里原全员 AWAY，立即触发 arrive_home 开客厅大灯；
        - False（not_home）：若全部登记成员均明确为 False 且连续断连 >= offline_grace_seconds，
          自动置全员 AWAY 并触发 leave_home（全屋关灯+空调）。
        """
        ts = time.time() if now_ts is None else now_ts
        now_s = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        logs: list[str] = []
        tracked = list(members)

        with self._lock:
            changed_disk = False
            prev_states: dict[str, MemberZone] = {m: self.get_member_state(m) for m in tracked}
            was_all_away = bool(tracked) and all(prev_states[m] == "AWAY" for m in tracked)
            newly_arrived: list[str] = []

            for name, state_val in tracker_states.items():
                if state_val is None:
                    continue
                rec = dict(self._records.get(name) or {})
                prev_state = self.get_member_state(name)
                prev_online = rec.get("router_online")
                rec["router_online"] = state_val
                rec["router_checked_at"] = now_s

                if state_val is True:
                    if prev_online is False:
                        logs.append(f"📡 路由器上线：「{name}」已连上华为子母路由 Wi-Fi")
                    if rec.pop("awaiting_router_arrival", None):
                        logs.append(f"📡 路由器确认到家：「{name}」已连上家庭 Wi-Fi，离家检测已重新上膛")
                    rec["last_router_home_ts"] = ts
                    rec["last_router_home_at"] = now_s
                    rec.pop("router_offline_since_ts", None)
                    if prev_state != "HOME":
                        rec["state"] = "HOME"
                        rec["distance_m"] = 0
                        rec["source"] = "router_wifi"
                        rec["updated_at"] = now_s
                        rec["updated_ts"] = ts
                        newly_arrived.append(name)
                        logs.append(f"📡 路由器校准：「{name}」连上家庭 Wi-Fi，状态由 {prev_state} 校准为 在家")
                    changed_disk = True
                else:
                    if prev_online is not False:
                        rec["router_offline_since_ts"] = ts
                        logs.append(f"📴 路由器断连：「{name}」已离开华为子母路由 Wi-Fi")
                        changed_disk = True
                    elif "router_offline_since_ts" not in rec:
                        rec["router_offline_since_ts"] = float(rec.get("last_router_home_ts") or ts)
                        changed_disk = True
                    elif "router_checked_at" not in self._records.get(name, {}):
                        changed_disk = True

                self._records[name] = rec

            if was_all_away and newly_arrived:
                if changed_disk and persist:
                    self._save()
                arriver = "、".join(newly_arrived)
                return LanBackgroundOutcome(
                    logs=tuple(logs),
                    trigger_mode="arrive_home",
                    notify_text=(
                        f"📡 华为路由器检测到「{arriver}」已连上家庭 Wi-Fi\n"
                        f"🏠 家里原为无人状态，首位成员归来，自动触发回家模式！"
                    ),
                    all_away=False,
                )

            cur_states: dict[str, MemberZone] = {m: self.get_member_state(m) for m in tracked}
            all_away_now = bool(tracked) and all(cur_states[m] == "AWAY" for m in tracked)

            # 检查是否全部登记成员均由路由器明确报告 not_home 且持续 >= offline_grace_seconds
            # 严格边沿状态机原则：只要任意成员处于 awaiting_router_arrival（手机围栏刚触发回家，人正在路上还没连上 Wi-Fi），
            # 路由器绝对不触发离家关灯，必须等路由器先检测到他真实到家（home）后，才为下一次离家上膛！
            if (
                tracked
                and not all_away_now
                and all(tracker_states.get(m) is False for m in tracked)
            ):
                all_exceeded = True
                for m in tracked:
                    rec = self._records.get(m) or {}
                    if rec.get("awaiting_router_arrival"):
                        all_exceeded = False
                        break
                    last_home = float(rec.get("last_router_home_ts") or 0.0)
                    offline_since = float(rec.get("router_offline_since_ts") or 0.0)
                    updated_ts = self._parse_record_updated_ts(rec)
                    ref_ts = max(last_home, updated_ts) if (last_home > 0 or updated_ts > 0) else offline_since
                    if ref_ts <= 0 or (ts - ref_ts) < offline_grace_seconds:
                        all_exceeded = False
                        break
                if all_exceeded:
                    mins = max(1, int(offline_grace_seconds // 60))
                    for m in tracked:
                        rec = dict(self._records.get(m) or {})
                        rec["state"] = "AWAY"
                        rec["source"] = "router_away"
                        rec["router_online"] = False
                        rec["updated_at"] = now_s
                        rec["updated_ts"] = ts
                        self._records[m] = rec
                    if persist:
                        self._save()
                    logs.append(f"📡 路由器兜底触发离家：全体成员（{'、'.join(tracked)}）已真实断连超 {mins} 分钟")
                    return LanBackgroundOutcome(
                        logs=tuple(logs),
                        trigger_mode="leave_home",
                        notify_text=(
                            f"📡 华为路由器确认全体成员（{'、'.join(tracked)}）已断连家庭 Wi-Fi 超过 {mins} 分钟\n"
                            f"🏠 自动触发离家模式！"
                        ),
                        all_away=True,
                    )

            if changed_disk and persist:
                self._save()

            return LanBackgroundOutcome(
                logs=tuple(logs),
                all_away=all_away_now,
            )

    def calibrate_members_on_event(
        self,
        members: tuple[str, ...],
        probe_results: dict[str, bool],
        offline_grace_seconds: int = 600,
        exclude_user: str | None = None,
        persist: bool = True,
        authoritative: bool = False,
    ) -> list[str]:
        """在收到任意成员的离家/回家事件瞬间，基于路由器真实关联或局域网探测校准其他成员状态：
        - 实时在线 -> 铁证在家，若原为 AWAY/UNKNOWN 立刻校准为 HOME；
        - 实时离线 -> 若为权威路由器断连（authoritative=True）或已超过 offline_grace_seconds，
          清除历史假 HOME，校准为 AWAY。
        """
        now_ts = time.time()
        now_s = self._now_str()
        notes: list[str] = []
        tag = "📡 路由器校准" if authoritative else "📶 Wi-Fi校准"
        src_name = "router_calibrated" if authoritative else "lan_calibrated"

        with self._lock:
            changed = False
            for name, is_online in probe_results.items():
                if exclude_user and name == exclude_user:
                    continue
                if members and name not in members:
                    continue

                rec = dict(self._records.get(name) or {})
                prev_state = self.get_member_state(name)
                if authoritative:
                    rec["router_online"] = is_online
                    rec["router_checked_at"] = now_s
                else:
                    rec["lan_online"] = is_online
                    rec["lan_checked_at"] = now_s

                if is_online:
                    if authoritative:
                        rec["last_router_home_ts"] = now_ts
                        rec["last_router_home_at"] = now_s
                        rec.pop("router_offline_since_ts", None)
                    else:
                        rec["last_lan_seen_ts"] = now_ts
                        rec["last_lan_seen_at"] = now_s
                    if prev_state != "HOME":
                        rec["state"] = "HOME"
                        rec["distance_m"] = 0
                        rec["source"] = src_name
                        rec["updated_at"] = now_s
                        rec["updated_ts"] = now_ts
                        notes.append(f"{tag}：「{name}」当前连在家里 Wi-Fi，校准为 在家")
                    changed = True
                else:
                    last_seen_ts = float(
                        rec.get("last_router_home_ts" if authoritative else "last_lan_seen_ts") or 0.0
                    )
                    last_ref_ts = max(last_seen_ts, self._parse_record_updated_ts(rec))
                    offline_secs = (now_ts - last_ref_ts) if last_ref_ts > 0 else float(offline_grace_seconds + 1)

                    if prev_state == "HOME" and (authoritative or offline_secs >= offline_grace_seconds):
                        rec["state"] = "AWAY"
                        rec["source"] = src_name
                        rec["updated_at"] = now_s
                        rec["updated_ts"] = now_ts
                        if authoritative:
                            notes.append(f"{tag}：「{name}」已不在华为路由器连接列表，历史在家状态校准为 离家")
                        else:
                            mins = int(offline_secs // 60)
                            notes.append(f"{tag}：「{name}」已不在家 Wi-Fi（离线约 {mins} 分钟），历史在家状态校准为 离家")
                        changed = True
                    elif prev_state == "UNKNOWN" and (authoritative or offline_secs >= offline_grace_seconds):
                        rec["state"] = "AWAY"
                        rec["source"] = src_name
                        rec["updated_at"] = now_s
                        rec["updated_ts"] = now_ts
                        notes.append(f"{tag}：「{name}」未连接家里 Wi-Fi，校准为 离家")
                        changed = True
                    else:
                        changed = True

                self._records[name] = rec

            if changed and persist:
                self._save()

        return notes

    def update_member(
        self,
        members: tuple[str, ...],
        user: str,
        target_state: Literal["HOME", "AWAY"],
        distance_m: int | float | None = None,
        source: str = "geofence",
        persist: bool = True,
        calibration_notes: list[str] | None = None,
    ) -> HouseholdDecision:
        """更新单个成员的在/离家状态，并基于全体登记成员计算是否应触发开关灯。"""
        with self._lock:
            tracked = list(members)
            unregistered_note = ""
            if user not in tracked:
                tracked.append(user)
                unregistered_note = f"\n⚠️ 提示：成员「{user}」未在 devices.yaml 的 household.members 中登记，已临时计入。"

            prev_user_state = self.get_member_state(user)
            prev_states: dict[str, MemberZone] = {m: self.get_member_state(m) for m in tracked}

            if source == "home_wifi" and target_state == "HOME" and prev_user_state == "HOME":
                if persist:
                    rec = dict(self._records.get(user) or {})
                    now_ts = time.time()
                    now_s = self._now_str()
                    rec.update(
                        {
                            "state": "HOME",
                            "distance_m": 0 if distance_m is None else distance_m,
                            "source": source,
                            "updated_at": now_s,
                            "updated_ts": now_ts,
                            "last_lan_seen_ts": now_ts,
                            "last_lan_seen_at": now_s,
                            "lan_online": True,
                        }
                    )
                    self._records[user] = rec
                    self._save()
                return HouseholdDecision(
                    trigger_mode=None,
                    summary=f"成员「{user}」已连上家庭 Wi-Fi（原状态已在家，静默同步）。",
                    silent=True,
                )

            was_all_away = all(prev_states[m] == "AWAY" for m in tracked)
            prev_home_members = [m for m in tracked if prev_states[m] == "HOME"]

            new_states = dict(prev_states)
            new_states[user] = target_state

            if persist:
                rec = dict(self._records.get(user) or {})
                now_ts = time.time()
                now_s = self._now_str()
                rec.update(
                    {
                        "state": target_state,
                        "distance_m": distance_m,
                        "source": source,
                        "updated_at": now_s,
                        "updated_ts": now_ts,
                    }
                )
                if source == "home_wifi" and target_state == "HOME":
                    rec["last_lan_seen_ts"] = now_ts
                    rec["last_lan_seen_at"] = now_s
                    rec["lan_online"] = True
                    rec.pop("awaiting_router_arrival", None)
                elif target_state == "HOME" and source in ("gnss_fence", "geofence"):
                    # 手机围栏触发回家，若路由器尚未看到在线，则挂起等待路由器先看到 home 后再为下一次离家上膛
                    if rec.get("router_online") is not True:
                        rec["awaiting_router_arrival"] = True
                elif target_state == "AWAY":
                    rec["lan_online"] = False
                    rec.pop("awaiting_router_arrival", None)
                self._records[user] = rec
                self._save()

            dist_part = f"（距家 {int(round(distance_m))}m）" if distance_m is not None else ""
            src_part = "（连上家庭 Wi-Fi）" if source == "home_wifi" else dist_part
            cal_block = ("\n" + "\n".join(calibration_notes)) if calibration_notes else ""

            if target_state == "AWAY":
                if all(new_states[m] == "AWAY" for m in tracked):
                    return HouseholdDecision(
                        trigger_mode="leave_home",
                        summary=(
                            f"📍 「{user}」已离家{src_part}{cal_block}\n"
                            f"🏠 全体成员（{'、'.join(tracked)}）均已离家，触发离家模式！"
                            f"{unregistered_note}"
                        ),
                    )
                staying = [
                    f"{m}({ZONE_LABELS.get(new_states[m], new_states[m])})"
                    for m in tracked
                    if new_states[m] != "AWAY"
                ]
                return HouseholdDecision(
                    trigger_mode=None,
                    summary=(
                        f"📍 「{user}」已离家{src_part}{cal_block}\n"
                        f"🛡️ 仍有成员未离家：{'、'.join(staying)}，**暂不关灯**。"
                        f"{unregistered_note}"
                    ),
                )

            # target_state == "HOME"
            if was_all_away:
                return HouseholdDecision(
                    trigger_mode="arrive_home",
                    summary=(
                        f"📍 「{user}」即将到家{src_part}{cal_block}\n"
                        f"🏠 家里原为无人状态，首位成员归来，触发回家模式！"
                        f"{unregistered_note}"
                    ),
                )

            if prev_home_members:
                others = [m for m in prev_home_members if m != user]
                if others:
                    return HouseholdDecision(
                        trigger_mode=None,
                        summary=(
                            f"📍 「{user}」已到家附近{src_part}{cal_block}\n"
                            f"ℹ️ 家里已有成员在家（{'、'.join(others)}），无需重复开灯。"
                            f"{unregistered_note}"
                        ),
                    )
                return HouseholdDecision(
                    trigger_mode=None,
                    summary=(
                        f"📍 「{user}」状态维持在家{src_part}{cal_block}，无需重复开灯。"
                        f"{unregistered_note}"
                    ),
                )

            if prev_user_state == "UNKNOWN":
                return HouseholdDecision(
                    trigger_mode=None,
                    summary=(
                        f"📍 「{user}」首次标定为在家{src_part}{cal_block}（原状态未标定，本次仅同步状态、暂不触发开灯）。"
                        f"{unregistered_note}"
                    ),
                )

            unknowns = [m for m in tracked if prev_states[m] == "UNKNOWN" and m != user]
            if unknowns:
                return HouseholdDecision(
                    trigger_mode=None,
                    summary=(
                        f"📍 「{user}」已标定为在家{src_part}{cal_block}\n"
                        f"ℹ️ 其他成员（{'、'.join(unknowns)}）尚无历史状态，本次仅同步状态、暂不触发开灯。"
                        f"{unregistered_note}"
                    ),
                )

            return HouseholdDecision(
                trigger_mode="arrive_home",
                summary=(
                    f"📍 「{user}」即将到家{src_part}{cal_block}\n"
                    f"🏠 触发回家模式！"
                    f"{unregistered_note}"
                ),
            )

    def format_status(
        self,
        members: tuple[str, ...],
        lan_devices: dict[str, str] | None = None,
        router_trackers: dict[str, str] | None = None,
    ) -> str:
        with self._lock:
            effective_lan = self._effective_lan_devices_unlocked(lan_devices)
            tracked = list(members)
            for k in self._records.keys():
                if k not in tracked:
                    tracked.append(k)
            if not tracked:
                return "👥 尚未在 devices.yaml 的 household.members 中配置家庭成员。"

            lines = ["👥 当前家庭成员在/离家状态："]
            home_cnt = 0
            away_cnt = 0
            for m in tracked:
                rec = self._records.get(m) or {}
                state = self.get_member_state(m)
                if state == "HOME":
                    home_cnt += 1
                elif state == "AWAY":
                    away_cnt += 1
                label = ZONE_LABELS.get(state, state)
                updated = rec.get("updated_at")
                dist = rec.get("distance_m")
                src = rec.get("source")
                extra_parts: list[str] = []
                if src == "home_wifi":
                    extra_parts.append("手机Wi-Fi")
                elif src in ("router_wifi", "router_away", "router_calibrated"):
                    extra_parts.append("华为路由器")
                elif src in ("lan_wifi", "lan_calibrated", "lan_wifi_away"):
                    extra_parts.append("局域网Wi-Fi" if src == "lan_wifi_away" else "局域网Wi-Fi校准")
                elif dist is not None:
                    extra_parts.append(f"{int(round(float(dist)))}m")
                if updated:
                    extra_parts.append(str(updated))
                if router_trackers and router_trackers.get(m):
                    r_flag = rec.get("router_online")
                    if r_flag is True:
                        extra_parts.append("路由器在线")
                    elif r_flag is False:
                        extra_parts.append("路由器断连")
                else:
                    member_ip = effective_lan.get(m, "")
                    if member_ip:
                        lan_flag = rec.get("lan_online")
                        if lan_flag is True:
                            extra_parts.append(f"Wi-Fi在线 {member_ip}")
                        elif lan_flag is False:
                            extra_parts.append(f"Wi-Fi离线 {member_ip}")
                        else:
                            extra_parts.append(f"已记IP {member_ip}")
                extra = f"（{' · '.join(extra_parts)}）" if extra_parts else ""
                lines.append(f"- {m}：{label}{extra}")

            if away_cnt == len(tracked):
                summary = "当前判定：家里无人（全员离家）"
            elif home_cnt > 0:
                summary = f"当前判定：家里有人（{home_cnt}/{len(tracked)} 人在家）"
            else:
                summary = "当前判定：等待所有成员完成首次定位标定"
            lines.append(summary)
            return "\n".join(lines)
