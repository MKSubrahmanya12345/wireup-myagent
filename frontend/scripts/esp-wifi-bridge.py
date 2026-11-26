#!/usr/bin/env python3
"""
WireUp ESP32 Wi-Fi bridge.

Creates a Linux TAP interface, gives it a real host IP, lets the host kernel do
DHCP relay/DNS/NAT, and relays Ethernet frames between that TAP and the browser
simulator over a small length-prefixed TCP protocol.

The browser side is the Vite `/esp-wifi-bridge` WebSocket endpoint. No API
responses are faked: TCP/TLS is terminated by the real remote server.

Usage:
  sudo python3 scripts/esp-wifi-bridge.py

Optional:
  ESP_WIFI_BRIDGE_TAP=tap-wireup
  ESP_WIFI_BRIDGE_PORT=8787
  ESP_WIFI_BRIDGE_NET=10.13.37.0/24
  ESP_WIFI_BRIDGE_GATEWAY=10.13.37.1
  ESP_WIFI_BRIDGE_GUEST=10.13.37.2
"""

from __future__ import annotations

import fcntl
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import threading

TAP_NAME = os.environ.get("ESP_WIFI_BRIDGE_TAP", "tap-wireup")[:15]
PORT = int(os.environ.get("ESP_WIFI_BRIDGE_PORT", "8787"))
NET_CIDR = os.environ.get("ESP_WIFI_BRIDGE_NET", "10.13.37.0/24")
GATEWAY = os.environ.get("ESP_WIFI_BRIDGE_GATEWAY", "10.13.37.1")
GUEST = os.environ.get("ESP_WIFI_BRIDGE_GUEST", "10.13.37.2")
NETMASK = "255.255.255.0"
GATEWAY_MAC = bytes.fromhex("02000a0d2501")
MAX_FRAME = 9216
COMMENT = "wireup-esp-wifi-bridge"

TUNSETIFF = 0x400454CA
IFF_TAP = 0x0002
IFF_NO_PI = 0x1000

running = True
tap_fd = -1
clients: set[socket.socket] = set()
clients_lock = threading.Lock()
write_lock = threading.Lock()
nat_rules: list[tuple[str, list[str]]] = []


def run(*args: str, check: bool = True, quiet: bool = False) -> subprocess.CompletedProcess:
    if quiet:
        return subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return subprocess.run(args, check=check)


def iptables(*args: str) -> str:
    for binary in ("iptables", "iptables-legacy"):
        if subprocess.run(["sh", "-c", f"command -v {binary}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            return binary
    raise RuntimeError("iptables is required for the host NAT bridge")


def uplink_interface() -> str:
    try:
        out = subprocess.check_output(["ip", "-o", "route", "get", "1.1.1.1"], text=True)
        match = re.search(r"\bdev\s+(\S+)", out)
        if match and match.group(1) != TAP_NAME:
            return match.group(1)
    except (OSError, subprocess.CalledProcessError):
        pass
    with open("/proc/net/route", encoding="utf-8") as route_file:
        for line in route_file.readlines()[1:]:
            fields = line.split()
            if len(fields) > 1 and fields[1] == "00000000":
                return fields[0]
    raise RuntimeError("Could not find the host's default-route interface")


def setup_network() -> str:
    if os.geteuid() != 0:
        raise RuntimeError("Run the bridge with sudo; it needs /dev/net/tun and iptables")

    global tap_fd
    tap_fd = os.open("/dev/net/tun", os.O_RDWR)
    request = struct.pack("16sH", TAP_NAME.encode(), IFF_TAP | IFF_NO_PI)
    result = fcntl.ioctl(tap_fd, TUNSETIFF, request)
    name = result[:16].rstrip(b"\0").decode()
    run("ip", "addr", "add", f"{GATEWAY}/24", "dev", name, check=False, quiet=True)
    run("ip", "link", "set", name, "up")
    run("sysctl", "-w", f"net.ipv4.conf.{name}.rp_filter=0", quiet=True)

    uplink = uplink_interface()
    binary = iptables()
    run("sysctl", "-w", "net.ipv4.ip_forward=1", quiet=True)

    rules: list[tuple[str, list[str]]] = [
        ("nat", ["POSTROUTING", "-s", NET_CIDR, "-o", uplink, "-j", "MASQUERADE", "-m", "comment", "--comment", COMMENT]),
        ("filter", ["FORWARD", "-i", name, "-o", uplink, "-s", NET_CIDR, "-j", "ACCEPT", "-m", "comment", "--comment", COMMENT]),
        ("filter", ["FORWARD", "-i", uplink, "-o", name, "-m", "state", "--state", "RELATED,ESTABLISHED", "-j", "ACCEPT", "-m", "comment", "--comment", COMMENT]),
    ]
    for table, args in rules:
        check_args = [binary, "-t", table, "-C", *args]
        if subprocess.run(check_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
            run(binary, "-t", table, "-A", *args)
            nat_rules.append((table, args))
    print(f"TAP {name}: guest {GUEST} -> gateway {GATEWAY} via {uplink}", flush=True)
    print(f"TCP relay listening on 127.0.0.1:{PORT}", flush=True)
    return uplink


def cleanup() -> None:
    global running, tap_fd
    running = False
    binary = None
    try:
        binary = iptables()
    except RuntimeError:
        pass
    if binary:
        for table, args in reversed(nat_rules):
            run(binary, "-t", table, "-D", *args, check=False, quiet=True)
    for client in list(clients):
        try:
            client.close()
        except OSError:
            pass
    if tap_fd >= 0:
        try:
            os.close(tap_fd)
        except OSError:
            pass
        tap_fd = -1


def checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    total = sum((data[i] << 8) + data[i + 1] for i in range(0, len(data), 2))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def ipv4_packet(source: str, destination: str, payload: bytes, protocol: int) -> bytes:
    header = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, 20 + len(payload), 0, 0, 64, protocol, 0,
        socket.inet_aton(source), socket.inet_aton(destination),
    )
    value = checksum(header)
    return header[:10] + struct.pack("!H", value) + header[12:] + payload


def udp_packet(source_port: int, destination_port: int, payload: bytes) -> bytes:
    return struct.pack("!HHHH", source_port, destination_port, 8 + len(payload), 0) + payload


def dhcp_message_type(dhcp: bytes) -> int:
    if len(dhcp) < 244 or dhcp[236:240] != bytes.fromhex("63825363"):
        return 0
    offset = 240
    while offset + 2 <= len(dhcp):
        code, length = dhcp[offset], dhcp[offset + 1]
        offset += 2
        if code == 255:
            break
        if code == 53 and length >= 1 and offset <= len(dhcp):
            return dhcp[offset]
        offset += length
    return 0


def dhcp_reply(request: bytes, message_type: int) -> bytes | None:
    if len(request) < 14 + 20 + 8 + 236 or request[12:14] != b"\x08\x00":
        return None
    ip = request[14:]
    ihl = (ip[0] & 0x0F) * 4
    if (ip[0] >> 4) != 4 or ihl < 20 or ip[9] != 17:
        return None
    udp_offset = ihl
    if len(ip) < udp_offset + 8:
        return None
    destination_port = struct.unpack("!H", ip[udp_offset + 2:udp_offset + 4])[0]
    if destination_port != 67:
        return None
    dhcp = ip[udp_offset + 8:]
    if len(dhcp) < 240 or dhcp[0] != 1 or dhcp[236:240] != bytes.fromhex("63825363"):
        return None

    bootp = bytearray(236)
    bootp[0:4] = bytes([2, 1, 6, 0])  # BOOTP reply, Ethernet, 6-byte MAC
    bootp[4:8] = dhcp[4:8]            # transaction id
    bootp[8:10] = dhcp[8:10]          # flags
    bootp[12:16] = dhcp[12:16]        # client address
    bootp[16:20] = socket.inet_aton(GUEST)
    bootp[20:24] = socket.inet_aton(GATEWAY)
    bootp[28:44] = dhcp[28:44]        # client hardware address

    options = bytearray()
    options += bytes([53, 2, message_type, 54, 4]) + socket.inet_aton(GATEWAY)
    options += bytes([1, 4]) + socket.inet_aton(NETMASK)
    options += bytes([3, 4]) + socket.inet_aton(GATEWAY)
    options += bytes([6, 4]) + socket.inet_aton(GATEWAY)
    options += bytes([51, 4]) + struct.pack("!I", 3600)
    options.append(255)

    bootp[236:240] = bytes.fromhex("63825363")
    packet = bytes(bootp) + bytes(options)
    udp = udp_packet(67, 68, packet)
    ip_packet = ipv4_packet(GATEWAY, "255.255.255.255", udp, 17)
    return b"\xff" * 6 + GATEWAY_MAC + b"\x08\x00" + ip_packet


def recv_exact(client: socket.socket, count: int) -> bytes | None:
    data = b""
    while len(data) < count:
        try:
            chunk = client.recv(count - len(data))
        except OSError:
            return None
        if not chunk:
            return None
        data += chunk
    return data


def broadcast(frame: bytes) -> None:
    payload = struct.pack("!I", len(frame)) + frame
    with clients_lock:
        targets = list(clients)
    for client in targets:
        try:
            client.sendall(payload)
        except OSError:
            pass


def handle_client(client: socket.socket, address: tuple) -> None:
    print(f"Browser bridge connected from {address[0]}:{address[1]}", flush=True)
    with clients_lock:
        clients.add(client)
    try:
        while running:
            header = recv_exact(client, 4)
            if header is None:
                break
            length = struct.unpack("!I", header)[0]
            if length < 14 or length > MAX_FRAME:
                break
            frame = recv_exact(client, length)
            if frame is None:
                break
            with write_lock:
                os.write(tap_fd, frame)
    finally:
        with clients_lock:
            clients.discard(client)
        try:
            client.close()
        except OSError:
            pass
        print("Browser bridge disconnected", flush=True)


def tap_reader() -> None:
    while running and tap_fd >= 0:
        try:
            readable, _, _ = select.select([tap_fd], [], [], 0.5)
        except (OSError, ValueError):
            break
        if not readable:
            continue
        try:
            frame = os.read(tap_fd, 65535)
        except OSError:
            break
        if not frame:
            continue
        message_type = dhcp_message_type(frame)
        if message_type in (1, 3):
            reply = dhcp_reply(frame, 2 if message_type == 1 else 5)
            if reply:
                with write_lock:
                    os.write(tap_fd, reply)
        broadcast(frame)


def serve() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", PORT))
    listener.listen(8)
    listener.settimeout(0.5)
    threading.Thread(target=tap_reader, daemon=True).start()
    try:
        while running:
            try:
                client, address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=handle_client, args=(client, address), daemon=True).start()
    finally:
        listener.close()


def main() -> int:
    signal.signal(signal.SIGINT, lambda *_: cleanup())
    signal.signal(signal.SIGTERM, lambda *_: cleanup())
    try:
        setup_network()
        serve()
    except Exception as error:
        print(f"Wi-Fi bridge failed: {error}", file=sys.stderr, flush=True)
        cleanup()
        return 1
    finally:
        cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
