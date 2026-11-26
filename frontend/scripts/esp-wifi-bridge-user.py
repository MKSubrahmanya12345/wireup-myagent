#!/usr/bin/env python3
"""
Unprivileged WireUp ESP32 Wi-Fi bridge worker.

Run inside `unshare --user --map-root-user --net`; slirp4netns creates a TAP in
that network namespace and does real host NAT. This worker binds a promiscuous
AF_PACKET socket to that TAP, so guest Ethernet frames from the browser can be
sent into the host network and real replies can be delivered back. Vite owns the
host-visible WebSocket and exchanges length-prefixed Ethernet frames over
stdin/stdout. No API response is fabricated.
"""

from __future__ import annotations

import os
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

TAP_NAME = os.environ.get("ESP_WIFI_BRIDGE_TAP", "tap-wireup")[:15]
NET_CIDR = os.environ.get("ESP_WIFI_BRIDGE_NET", "10.13.37.0/24")
GATEWAY = os.environ.get("ESP_WIFI_BRIDGE_GATEWAY", "10.13.37.2")
DNS = os.environ.get("ESP_WIFI_BRIDGE_DNS", "10.13.37.3")
GUEST = os.environ.get("ESP_WIFI_BRIDGE_GUEST", "10.13.37.15")
NETMASK = os.environ.get("ESP_WIFI_BRIDGE_NETMASK", "255.255.255.0")
GATEWAY_MAC = bytes.fromhex(os.environ.get("ESP_WIFI_BRIDGE_MAC", "02000a0d2502"))
MAX_FRAME = 9216

SOL_PACKET = 263
PACKET_IGNORE_OUTGOING = 23

running = True
guest_socket: socket.socket | None = None
stdout_lock = threading.Lock()


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def open_guest_socket(timeout_seconds: float = 12.0) -> socket.socket:
    """Bind to the TAP that slirp4netns creates in this network namespace."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        found = subprocess.run(
            ["ip", "link", "show", TAP_NAME], capture_output=True, text=True
        )
        if found.returncode == 0:
            break
        time.sleep(0.1)
    else:
        raise RuntimeError(f"Timed out waiting for slirp4netns TAP {TAP_NAME}")

    for args in (
        ["ip", "link", "set", "dev", TAP_NAME, "up"],
        ["ip", "link", "set", "dev", TAP_NAME, "promisc", "on"],
    ):
        result = subprocess.run(args, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(f"Could not configure {TAP_NAME}: {result.stderr.strip()}")

    packet = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(socket.ETH_P_ALL))
    try:
        packet.setsockopt(SOL_PACKET, PACKET_IGNORE_OUTGOING, 1)
        packet.bind((TAP_NAME, 0, socket.htons(socket.ETH_P_ALL)))
    except Exception:
        packet.close()
        raise
    log(f"BRIDGE_READY tap={TAP_NAME} cidr={NET_CIDR} guest={GUEST}")
    return packet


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
    bootp[0:4] = bytes([2, 1, 6, 0])
    bootp[4:8] = dhcp[4:8]
    bootp[8:10] = dhcp[8:10]
    bootp[12:16] = dhcp[12:16]
    bootp[16:20] = socket.inet_aton(GUEST)
    bootp[20:24] = socket.inet_aton(GATEWAY)
    bootp[28:44] = dhcp[28:44]

    options = bytearray()
    options += bytes([53, 2, message_type, 54, 4]) + socket.inet_aton(GATEWAY)
    options += bytes([1, 4]) + socket.inet_aton(NETMASK)
    options += bytes([3, 4]) + socket.inet_aton(GATEWAY)
    options += bytes([6, 4]) + socket.inet_aton(DNS)
    options += bytes([51, 4]) + struct.pack("!I", 3600)
    options.append(255)

    bootp[236:240] = bytes.fromhex("63825363")
    packet = bytes(bootp) + bytes(options)
    udp = udp_packet(67, 68, packet)
    ip_packet = ipv4_packet(GATEWAY, "255.255.255.255", udp, 17)
    return b"\xff" * 6 + GATEWAY_MAC + b"\x08\x00" + ip_packet


def emit(frame: bytes) -> None:
    with stdout_lock:
        sys.stdout.buffer.write(struct.pack("!I", len(frame)) + frame)
        sys.stdout.buffer.flush()


def host_reader(packet: socket.socket) -> None:
    """Deliver frames from slirp4netns back to the guest emulator."""
    while running:
        try:
            readable, _, _ = select.select([packet], [], [], 0.5)
        except (OSError, ValueError):
            break
        if not readable:
            continue
        try:
            frame, _ = packet.recvfrom(65535)
        except OSError:
            break
        if frame:
            emit(frame)


def read_exact(count: int) -> bytes | None:
    data = b""
    while len(data) < count:
        chunk = sys.stdin.buffer.read(count - len(data))
        if not chunk:
            return None
        data += chunk
    return data


def main() -> int:
    global running, guest_socket
    signal.signal(signal.SIGINT, lambda *_: setattr(sys.modules[__name__], "running", False))
    signal.signal(signal.SIGTERM, lambda *_: setattr(sys.modules[__name__], "running", False))
    try:
        guest_socket = open_guest_socket()
        threading.Thread(target=host_reader, args=(guest_socket,), daemon=True).start()
        while running:
            header = read_exact(4)
            if header is None:
                break
            length = struct.unpack("!I", header)[0]
            if length < 14 or length > MAX_FRAME:
                raise RuntimeError(f"Invalid Ethernet frame length {length}")
            frame = read_exact(length)
            if frame is None:
                break
            message_type = dhcp_message_type(frame)
            if message_type in (1, 3):
                reply = dhcp_reply(frame, 2 if message_type == 1 else 5)
                if reply:
                    emit(reply)
                continue
            guest_socket.send(frame)
    except Exception as error:
        log(f"BRIDGE_ERROR {error}")
        return 1
    finally:
        running = False
        if guest_socket is not None:
            try:
                guest_socket.close()
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
