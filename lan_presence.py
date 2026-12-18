"""家庭局域网 Wi-Fi 跨网段设备在线探测模块。

支持同网段（192.168.4.x）及经静态路由可达的上游网段（如 192.168.3.x），
无需 root/sudo 权限，采用「ICMP Ping + 多端口非阻塞 TCP SYN (识别连接成功或 RST)」组合探测，
最大化穿透手机防火墙并降低锁屏误判。
"""

from __future__ import annotations

import errno
import select
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor

# 常见探测端口：即使手机未开放端口，只要主机在线通常会立刻回 TCP RST (ECONNREFUSED)
DEFAULT_TCP_PROBE_PORTS: tuple[int, ...] = (62078, 80, 443, 5555, 8080, 5353)


def _ping_once(ip: str, count: int = 2, timeout_sec: int = 1) -> bool:
    try:
        proc = subprocess.run(
            ["ping", "-c", str(count), "-W", str(timeout_sec), ip],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=count * timeout_sec + 2,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _tcp_rst_or_open_probe(ip: str, ports: tuple[int, ...] = DEFAULT_TCP_PROBE_PORTS, timeout_sec: float = 1.2) -> bool:
    """并发向多个端口发起非阻塞 TCP 连接：连接成功或收到 ECONNREFUSED (RST) 均证明主机在线。"""
    sockets: list[socket.socket] = []
    try:
        for port in ports:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setblocking(False)
            err = sock.connect_ex((ip, port))
            if err in (0, errno.ECONNREFUSED):
                return True
            if err in (errno.EINPROGRESS, errno.EALREADY, errno.EWOULDBLOCK):
                sockets.append(sock)
            else:
                sock.close()

        if not sockets:
            return False

        _, writable, _ = select.select([], sockets, [], timeout_sec)
        for sock in writable:
            so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if so_err in (0, errno.ECONNREFUSED):
                return True
        return False
    except OSError:
        return False
    finally:
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass


def _arp_reachable(ip: str) -> bool:
    """同网段辅助检查内核邻居表（跨网段时通常无条目，仅作加分判断）。"""
    try:
        proc = subprocess.run(
            ["ip", "neigh", "show", ip],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode != 0:
            return False
        for line in proc.stdout.splitlines():
            if "REACHABLE" in line or "DELAY" in line:
                return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def probe_ip_online(ip: str, aggressive: bool = False) -> bool:
    """判断单个局域网 IP 当前是否在线。

    aggressive=True 用于收到离家/回家事件瞬间的强校准（额外多一轮探测以唤醒短休眠 Wi-Fi）。
    """
    clean_ip = (ip or "").strip()
    if not clean_ip:
        return False

    # 先发非阻塞 TCP 探针（极快，通常 <50ms 就能靠 RST 确认在线）
    if _tcp_rst_or_open_probe(clean_ip, timeout_sec=0.8):
        return True
    if _ping_once(clean_ip, count=2 if aggressive else 1, timeout_sec=1):
        return True
    if _arp_reachable(clean_ip):
        return True

    if aggressive:
        # 强校准模式再补一轮短间隔探测，尽量唤醒处于 Wi-Fi 省电周期的手机
        if _tcp_rst_or_open_probe(clean_ip, timeout_sec=1.2):
            return True
        if _ping_once(clean_ip, count=2, timeout_sec=1):
            return True
    return False


def probe_members_lan(
    lan_devices: dict[str, str],
    target_members: list[str] | tuple[str, ...] | None = None,
    aggressive: bool = False,
) -> dict[str, bool]:
    """并发探测指定成员的局域网在线状态，仅返回配置了非空 IP 的成员结果。"""
    to_check: dict[str, str] = {}
    if target_members is None:
        for name, ip in lan_devices.items():
            if ip.strip():
                to_check[name] = ip.strip()
    else:
        for name in target_members:
            ip = (lan_devices.get(name) or "").strip()
            if ip:
                to_check[name] = ip

    if not to_check:
        return {}

    results: dict[str, bool] = {}
    with ThreadPoolExecutor(max_workers=min(8, len(to_check)), thread_name_prefix="lan-probe") as pool:
        future_map = {
            pool.submit(probe_ip_online, ip, aggressive): name
            for name, ip in to_check.items()
        }
        for fut, name in future_map.items():
            try:
                results[name] = bool(fut.result())
            except Exception:
                results[name] = False
    return results
