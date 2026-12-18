"""本地命令行调试与联调工具（无需等待飞书配置即可测试 HA 与全部指令逻辑）。"""

from __future__ import annotations

import argparse
import sys

import requests

from command_router import CommandRouter
from config import HotReloadCatalog, load_settings
from ha_client import HomeAssistantClient
from household import HouseholdStateManager
from llm_intent import LocalLLMIntentParser


def cmd_check(_args: argparse.Namespace) -> int:
    settings = load_settings()
    print(f"HA 地址: {settings.ha_url}")
    print(f"HA_TOKEN 状态: {'已配置' if settings.has_ha_token else '未配置'}")
    print(
        f"飞书凭证状态: {'已配置' if settings.has_feishu_credentials else '待填写（REMOTE_LAMP_FEISHU_APP_ID / REMOTE_LAMP_FEISHU_APP_SECRET）'}"
    )
    print(
        f"私人群轮询通道: {'已配置 (' + settings.feishu_group_chat_id + ')' if settings.feishu_group_chat_id else '未配置'}"
    )
    print(
        f"自定义 Webhook: {'已配置' if settings.feishu_webhook_url else '未配置'}"
    )

    catalog = HotReloadCatalog(settings.devices_path).get()
    print(f"已加载设备数: {len(catalog.devices)}，模式数: {len(catalog.modes)}，家庭成员: {'、'.join(catalog.members) or '单人模式'}")
    for warning in catalog.warnings:
        print(f"[配置告警] {warning}")

    ha = HomeAssistantClient(settings)
    ok, detail = ha.check_connection()
    print(f"HA 连通性校验: {'✅ 通过' if ok else '❌ 失败'} - {detail}")

    if ok:
        rows = ha.get_device_statuses(catalog)
        missing = [r["name"] for r in rows if r["state"] == "missing"]
        unavailable = [r["name"] for r in rows if r["state"] == "unavailable"]
        print(f"实体匹配校验: 共 {len(rows)} 个配置设备，缺失 {len(missing)} 个，离线 {len(unavailable)} 个")
        if missing:
            print("  缺失实体:", "、".join(missing))
        if unavailable:
            print("  离线实体:", "、".join(unavailable))
    return 0 if ok else 1


def cmd_status(_args: argparse.Namespace) -> int:
    settings = load_settings()
    ha = HomeAssistantClient(settings)
    router = CommandRouter(ha, HotReloadCatalog(settings.devices_path))
    res = router.handle_message("状态")
    print(res.reply_text)
    return 0 if res.ok else 1


def cmd_mode(args: argparse.Namespace) -> int:
    settings = load_settings()
    ha = HomeAssistantClient(settings)
    catalog = HotReloadCatalog(settings.devices_path).get()
    res = ha.run_mode(catalog, args.name, dry_run=args.dry_run)
    print(res.format_summary())
    return 0 if res.all_ok else 1


def cmd_device(args: argparse.Namespace) -> int:
    settings = load_settings()
    ha = HomeAssistantClient(settings)
    catalog = HotReloadCatalog(settings.devices_path).get()
    res = ha.control_device(catalog, args.name, args.action, dry_run=args.dry_run)
    icon = "✅" if res.ok else "❌"
    print(f"{icon} {args.action} {res.device_name} ({res.entity_id}) -> {res.detail}")
    return 0 if res.ok else 1


def cmd_simulate(args: argparse.Namespace) -> int:
    settings = load_settings()
    ha = HomeAssistantClient(settings)
    router = CommandRouter(
        ha,
        HotReloadCatalog(settings.devices_path),
        geofence_cooldown_seconds=settings.geofence_cooldown_seconds,
        household_manager=HouseholdStateManager(settings.household_state_path),
        llm_parser=LocalLLMIntentParser(
            ollama_url=settings.ollama_url,
            model=settings.ollama_model,
            enabled=settings.ollama_enabled,
            timeout=settings.ollama_timeout,
        ),
    )
    res = router.handle_message(args.message, dry_run=args.dry_run, allow_llm=True)
    print(res.reply_text)
    return 0 if res.ok else 1


def cmd_test_webhook(args: argparse.Namespace) -> int:
    settings = load_settings()
    if not settings.feishu_webhook_url:
        print("❌ 未配置 REMOTE_LAMP_FEISHU_WEBHOOK_URL，请先在 .env 中填入自定义机器人 Webhook 地址。")
        return 1
    resp = requests.post(
        settings.feishu_webhook_url,
        json={"msg_type": "text", "content": {"text": args.message}},
        timeout=10,
    )
    try:
        data = resp.json()
    except ValueError:
        data = {"status_code": resp.status_code}
    code = data.get("code", data.get("StatusCode"))
    ok = resp.status_code == 200 and code == 0
    print(f"Webhook 发送结果: {'✅ 成功' if ok else '❌ 失败'} (HTTP {resp.status_code}, code={code})")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="智能家居本地控制与指令模拟工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="检查 .env 凭证状态、devices.yaml 与 HA 连通性（零密钥输出）")
    p_check.set_defaults(func=cmd_check)

    p_status = sub.add_parser("status", help="查看所有已配置设备的实时状态")
    p_status.set_defaults(func=cmd_status)

    p_mode = sub.add_parser("mode", help="执行指定模式（如 leave_home / arrive_home / 离家 / 回家）")
    p_mode.add_argument("name", help="模式名或中文别名")
    p_mode.add_argument("--dry-run", action="store_true", help="仅演练，不实际发送开关请求")
    p_mode.set_defaults(func=cmd_mode)

    p_dev = sub.add_parser("device", help="控制单个设备")
    p_dev.add_argument("name", help="devices.yaml 中的设备别名，如 客厅大灯")
    p_dev.add_argument("action", choices=["on", "off", "toggle"], help="动作")
    p_dev.add_argument("--dry-run", action="store_true", help="仅演练，不实际发送开关请求")
    p_dev.set_defaults(func=cmd_device)

    p_sim = sub.add_parser("simulate", help="模拟飞书消息指令，验证解析与回复")
    p_sim.add_argument("message", help="原始文本或 JSON 指令")
    p_sim.add_argument("--dry-run", action="store_true", help="仅演练，不实际发送开关请求")
    p_sim.set_defaults(func=cmd_simulate)

    p_wh = sub.add_parser("test-webhook", help="通过 .env 中的自定义 Webhook 发一条测试消息到私人群")
    p_wh.add_argument("message", nargs="?", default="状态", help="测试内容，默认发送只读命令「状态」")
    p_wh.set_defaults(func=cmd_test_webhook)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
