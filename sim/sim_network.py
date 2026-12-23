#!/usr/bin/env python3
"""
sim_network.py - Lightweight 25-device SNMP v2c CDP/LLDP network simulator.

Runs 25 simulated switches, routers, and access points across two sites
(Site A: 13 devices, Site B: 12 devices) linked by a dual-WAN backbone.
Every device binds its own IP address on UDP 161 (or a custom port for local
non-root testing) and answers real SNMP v2c GET / GETNEXT / GETBULK queries:

  - MIB-II system group (sysDescr, sysObjectID, sysUpTime, sysName, sysLocation)
  - IF-MIB ifTable & ifXTable (ifDescr, ifName, ifOperStatus, ifAlias, and
    increasing 32-bit/64-bit octet & packet counters)
  - CISCO-CDP-MIB (cdpGlobalDeviceId + cdpCacheTable with IPv4 addresses)
  - LLDP-MIB (lldpLoc* + lldpRemTable)

A small local HTTP control server (default 127.0.0.1:8099) lets simctl.sh
take any single device or whole site down/up without restarting containers.
When a device is down, its UDP socket stops answering SNMP (producing real
timeouts) and its neighbors flip their facing interface ifOperStatus to down(2).

Pure Python 3.10+ standard library; no third-party dependencies.
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import logging
import os
import selectors
import signal
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("sim-network")

# ---------------------------------------------------------------------------
# Minimal ASN.1 BER & SNMP v2c codec (pure stdlib)
# ---------------------------------------------------------------------------

T_INTEGER = 0x02
T_OCTETSTR = 0x04
T_NULL = 0x05
T_OID = 0x06
T_SEQUENCE = 0x30
T_IPADDRESS = 0x40
T_COUNTER32 = 0x41
T_GAUGE32 = 0x42
T_TIMETICKS = 0x43
T_COUNTER64 = 0x46

T_NO_SUCH_OBJ = 0x80
T_NO_SUCH_INST = 0x81
T_END_OF_MIB = 0x82

PDU_GET = 0xA0
PDU_GETNEXT = 0xA1
PDU_RESPONSE = 0xA2
PDU_GETBULK = 0xA5


class BERError(ValueError):
    pass


def ber_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    out: list[int] = []
    while n:
        out.insert(0, n & 0xFF)
        n >>= 8
    return bytes([0x80 | len(out)] + out)


def ber_tlv(tag: int, payload: bytes) -> bytes:
    return bytes([tag]) + ber_len(len(payload)) + payload


def enc_int(v: int) -> bytes:
    v = int(v)
    if v == 0:
        return b"\x00"
    n = (v.bit_length() + 8) // 8
    b = v.to_bytes(n, "big", signed=True)
    while len(b) > 1 and ((b[0] == 0x00 and b[1] < 0x80) or (b[0] == 0xFF and b[1] >= 0x80)):
        b = b[1:]
    return b


def enc_uint(v: int, bits: int) -> bytes:
    v = int(v) % (1 << bits)
    n = max(1, (v.bit_length() + 7) // 8)
    b = v.to_bytes(n, "big")
    if b[0] & 0x80:
        b = b"\x00" + b
    return b


def enc_oid(oid: tuple[int, ...]) -> bytes:
    if len(oid) < 2:
        oid = oid + (0,) * (2 - len(oid))
    subs = [oid[0] * 40 + oid[1]] + list(oid[2:])
    out = bytearray()
    for s in subs:
        chunk = [s & 0x7F]
        s >>= 7
        while s:
            chunk.insert(0, 0x80 | (s & 0x7F))
            s >>= 7
        out.extend(chunk)
    return bytes(out)


def encode_value(tag: int, value: Any) -> bytes:
    if tag == T_INTEGER:
        return ber_tlv(tag, enc_int(value))
    if tag == T_OCTETSTR:
        if isinstance(value, str):
            value = value.encode("utf-8")
        return ber_tlv(tag, bytes(value))
    if tag == T_NULL:
        return ber_tlv(tag, b"")
    if tag == T_OID:
        return ber_tlv(tag, enc_oid(value))
    if tag == T_IPADDRESS:
        if isinstance(value, str):
            value = socket.inet_aton(value)
        return ber_tlv(tag, bytes(value))
    if tag in (T_COUNTER32, T_GAUGE32, T_TIMETICKS):
        return ber_tlv(tag, enc_uint(value, 32))
    if tag == T_COUNTER64:
        return ber_tlv(tag, enc_uint(value, 64))
    if tag in (T_NO_SUCH_OBJ, T_NO_SUCH_INST, T_END_OF_MIB):
        return ber_tlv(tag, b"")
    raise BERError(f"unsupported tag 0x{tag:02x}")


def ber_read(buf: bytes, pos: int) -> tuple[int, bytes, int]:
    if pos >= len(buf):
        raise BERError("truncated")
    tag = buf[pos]
    pos += 1
    if pos >= len(buf):
        raise BERError("truncated length")
    lb = buf[pos]
    pos += 1
    if lb < 0x80:
        length = lb
    else:
        n = lb & 0x7F
        if n == 0 or pos + n > len(buf):
            raise BERError("bad length")
        length = int.from_bytes(buf[pos : pos + n], "big")
        pos += n
    if pos + length > len(buf):
        raise BERError("truncated value")
    return tag, buf[pos : pos + length], pos + length


def dec_int(b: bytes) -> int:
    if not b:
        return 0
    return int.from_bytes(b, "big", signed=True)


def dec_oid(b: bytes) -> tuple[int, ...]:
    if not b:
        return ()
    first = b[0]
    if first < 40:
        out = [0, first]
    elif first < 80:
        out = [1, first - 40]
    else:
        out = [2, first - 80]
    val = 0
    for byte in b[1:]:
        val = (val << 7) | (byte & 0x7F)
        if not (byte & 0x80):
            out.append(val)
            val = 0
    return tuple(out)


def decode_snmp_request(data: bytes) -> dict[str, Any]:
    t, body, _ = ber_read(data, 0)
    if t != T_SEQUENCE:
        raise BERError("not a sequence")
    p = 0
    t, v, p = ber_read(body, p)
    if t != T_INTEGER:
        raise BERError("bad version")
    version = dec_int(v)
    t, community, p = ber_read(body, p)
    if t != T_OCTETSTR:
        raise BERError("bad community")
    pdu_type, pdu, p = ber_read(body, p)
    q = 0
    t, v, q = ber_read(pdu, q)
    rid = dec_int(v)
    t, v, q = ber_read(pdu, q)
    f1 = dec_int(v)
    t, v, q = ber_read(pdu, q)
    f2 = dec_int(v)
    t, vbl, q = ber_read(pdu, q)
    if t != T_SEQUENCE:
        raise BERError("bad varbind list")
    varbinds: list[tuple[int, ...]] = []
    r = 0
    while r < len(vbl):
        t, vb, r = ber_read(vbl, r)
        if t != T_SEQUENCE:
            raise BERError("bad varbind")
        t1, o, s = ber_read(vb, 0)
        if t1 != T_OID:
            raise BERError("bad varbind oid")
        varbinds.append(dec_oid(o))
    return {
        "version": version,
        "community": bytes(community),
        "pdu_type": pdu_type,
        "request_id": rid,
        "f1": f1,
        "f2": f2,
        "varbinds": varbinds,
    }


def encode_varbind(oid: tuple[int, ...], tag: int, value: Any) -> bytes:
    return ber_tlv(T_SEQUENCE, ber_tlv(T_OID, enc_oid(oid)) + encode_value(tag, value))


def encode_snmp_response(
    version: int,
    community: bytes,
    request_id: int,
    error_status: int,
    error_index: int,
    varbinds: list[bytes],
) -> bytes:
    vbl = ber_tlv(T_SEQUENCE, b"".join(varbinds))
    pdu = ber_tlv(
        PDU_RESPONSE,
        encode_value(T_INTEGER, request_id)
        + encode_value(T_INTEGER, error_status)
        + encode_value(T_INTEGER, error_index)
        + vbl,
    )
    return ber_tlv(
        T_SEQUENCE,
        encode_value(T_INTEGER, version)
        + encode_value(T_OCTETSTR, community)
        + pdu,
    )


def oid_of(s: str) -> tuple[int, ...]:
    return tuple(int(x) for x in s.strip(".").split(".") if x)


# ---------------------------------------------------------------------------
# 25-device, 2-site simulated topology definition (generic names only)
# ---------------------------------------------------------------------------

DEVICE_SPECS: list[dict[str, Any]] = [
    # Site A (13 devices: 2 core, 2 dist, 4 access, 5 APs) -> host octets .11..23
    {"name": "site-a-core-01", "site": "site-a", "tier": "core", "octet": 11, "platform": "Cisco Catalyst 9500-48Y4C", "sys_descr": "Cisco IOS XE Software, Catalyst 9500-48Y4C (Simulated), Version 17.9.4a", "cdp": True, "lldp": True},
    {"name": "site-a-core-02", "site": "site-a", "tier": "core", "octet": 12, "platform": "Cisco Catalyst 9500-48Y4C", "sys_descr": "Cisco IOS XE Software, Catalyst 9500-48Y4C (Simulated), Version 17.9.4a", "cdp": True, "lldp": True},
    {"name": "site-a-dist-01", "site": "site-a", "tier": "dist", "octet": 13, "platform": "Cisco Catalyst 9300-48UXM", "sys_descr": "Cisco IOS XE Software, Catalyst 9300-48UXM (Simulated), Version 17.9.4a", "cdp": True, "lldp": True},
    {"name": "site-a-dist-02", "site": "site-a", "tier": "dist", "octet": 14, "platform": "Cisco Catalyst 9300-48UXM", "sys_descr": "Cisco IOS XE Software, Catalyst 9300-48UXM (Simulated), Version 17.9.4a", "cdp": True, "lldp": True},
    {"name": "site-a-acc-01",  "site": "site-a", "tier": "access", "octet": 15, "platform": "Cisco Catalyst 9200L-48P", "sys_descr": "Cisco IOS XE Software, Catalyst 9200L-48P (Simulated), Version 17.6.5", "cdp": True, "lldp": True},
    {"name": "site-a-acc-02",  "site": "site-a", "tier": "access", "octet": 16, "platform": "Cisco Catalyst 9200L-48P", "sys_descr": "Cisco IOS XE Software, Catalyst 9200L-48P (Simulated), Version 17.6.5", "cdp": True, "lldp": True},
    {"name": "site-a-acc-03",  "site": "site-a", "tier": "access", "octet": 17, "platform": "Cisco Catalyst 9200L-48P", "sys_descr": "Cisco IOS XE Software, Catalyst 9200L-48P (Simulated), Version 17.6.5", "cdp": True, "lldp": True},
    {"name": "site-a-acc-04",  "site": "site-a", "tier": "access", "octet": 18, "platform": "Cisco Catalyst 9200L-48P", "sys_descr": "Cisco IOS XE Software, Catalyst 9200L-48P (Simulated), Version 17.6.5", "cdp": True, "lldp": True},
    {"name": "site-a-ap-01",   "site": "site-a", "tier": "ap", "octet": 19, "platform": "Simulated Wi-Fi 6E AP", "sys_descr": "Simulated Enterprise Wi-Fi 6E Access Point, Firmware 2.4.1", "cdp": True, "lldp": True},
    {"name": "site-a-ap-02",   "site": "site-a", "tier": "ap", "octet": 20, "platform": "Simulated Wi-Fi 6E AP", "sys_descr": "Simulated Enterprise Wi-Fi 6E Access Point, Firmware 2.4.1", "cdp": True, "lldp": True},
    {"name": "site-a-ap-03",   "site": "site-a", "tier": "ap", "octet": 21, "platform": "Simulated Wi-Fi 6E AP", "sys_descr": "Simulated Enterprise Wi-Fi 6E Access Point, Firmware 2.4.1", "cdp": True, "lldp": True},
    {"name": "site-a-ap-04",   "site": "site-a", "tier": "ap", "octet": 22, "platform": "Simulated Wi-Fi 6E AP", "sys_descr": "Simulated Enterprise Wi-Fi 6E Access Point, Firmware 2.4.1", "cdp": True, "lldp": True},
    {"name": "site-a-ap-05",   "site": "site-a", "tier": "ap", "octet": 23, "platform": "Simulated Wi-Fi 6E AP", "sys_descr": "Simulated Enterprise Wi-Fi 6E Access Point, Firmware 2.4.1", "cdp": True, "lldp": True},
    # Site B (12 devices: 2 core, 2 dist, 4 access, 4 APs) -> host octets .24..35
    {"name": "site-b-core-01", "site": "site-b", "tier": "core", "octet": 24, "platform": "Cisco Catalyst 9500-48Y4C", "sys_descr": "Cisco IOS XE Software, Catalyst 9500-48Y4C (Simulated), Version 17.9.4a", "cdp": True, "lldp": True},
    {"name": "site-b-core-02", "site": "site-b", "tier": "core", "octet": 25, "platform": "Cisco Catalyst 9500-48Y4C", "sys_descr": "Cisco IOS XE Software, Catalyst 9500-48Y4C (Simulated), Version 17.9.4a", "cdp": True, "lldp": True},
    {"name": "site-b-dist-01", "site": "site-b", "tier": "dist", "octet": 26, "platform": "Cisco Catalyst 9300-48UXM", "sys_descr": "Cisco IOS XE Software, Catalyst 9300-48UXM (Simulated), Version 17.9.4a", "cdp": True, "lldp": True},
    {"name": "site-b-dist-02", "site": "site-b", "tier": "dist", "octet": 27, "platform": "Cisco Catalyst 9300-48UXM", "sys_descr": "Cisco IOS XE Software, Catalyst 9300-48UXM (Simulated), Version 17.9.4a", "cdp": True, "lldp": True},
    {"name": "site-b-acc-01",  "site": "site-b", "tier": "access", "octet": 28, "platform": "Cisco Catalyst 9200L-48P", "sys_descr": "Cisco IOS XE Software, Catalyst 9200L-48P (Simulated), Version 17.6.5", "cdp": True, "lldp": True},
    {"name": "site-b-acc-02",  "site": "site-b", "tier": "access", "octet": 29, "platform": "Cisco Catalyst 9200L-48P", "sys_descr": "Cisco IOS XE Software, Catalyst 9200L-48P (Simulated), Version 17.6.5", "cdp": True, "lldp": True},
    {"name": "site-b-acc-03",  "site": "site-b", "tier": "access", "octet": 30, "platform": "Cisco Catalyst 9200L-48P", "sys_descr": "Cisco IOS XE Software, Catalyst 9200L-48P (Simulated), Version 17.6.5", "cdp": True, "lldp": True},
    {"name": "site-b-acc-04",  "site": "site-b", "tier": "access", "octet": 31, "platform": "Cisco Catalyst 9200L-48P", "sys_descr": "Cisco IOS XE Software, Catalyst 9200L-48P (Simulated), Version 17.6.5", "cdp": True, "lldp": True},
    {"name": "site-b-ap-01",   "site": "site-b", "tier": "ap", "octet": 32, "platform": "Simulated Wi-Fi 6E AP", "sys_descr": "Simulated Enterprise Wi-Fi 6E Access Point, Firmware 2.4.1", "cdp": True, "lldp": True},
    {"name": "site-b-ap-02",   "site": "site-b", "tier": "ap", "octet": 33, "platform": "Simulated Wi-Fi 6E AP", "sys_descr": "Simulated Enterprise Wi-Fi 6E Access Point, Firmware 2.4.1", "cdp": True, "lldp": True},
    {"name": "site-b-ap-03",   "site": "site-b", "tier": "ap", "octet": 34, "platform": "Simulated Wi-Fi 6E AP", "sys_descr": "Simulated Enterprise Wi-Fi 6E Access Point, Firmware 2.4.1", "cdp": True, "lldp": True},
    {"name": "site-b-ap-04",   "site": "site-b", "tier": "ap", "octet": 35, "platform": "Simulated Wi-Fi 6E AP", "sys_descr": "Simulated Enterprise Wi-Fi 6E Access Point, Firmware 2.4.1", "cdp": True, "lldp": True},
]

# Bidirectional links: (dev_a, short_port_a, full_port_a, dev_b, short_port_b, full_port_b, speed_mbps)
LINK_SPECS: list[tuple[str, str, str, str, str, str, int]] = [
    # Dual WAN between Site A and Site B (2 links)
    ("site-a-core-01", "Te1/0/1", "TenGigabitEthernet1/0/1", "site-b-core-01", "Te1/0/1", "TenGigabitEthernet1/0/1", 10000),
    ("site-a-core-02", "Te1/0/1", "TenGigabitEthernet1/0/1", "site-b-core-02", "Te1/0/1", "TenGigabitEthernet1/0/1", 10000),

    # Site A: Core-to-Core (1)
    ("site-a-core-01", "Te1/0/2", "TenGigabitEthernet1/0/2", "site-a-core-02", "Te1/0/2", "TenGigabitEthernet1/0/2", 10000),
    # Site A: Core-to-Dist full mesh (4)
    ("site-a-core-01", "Te1/0/3", "TenGigabitEthernet1/0/3", "site-a-dist-01", "Te1/1/1", "TenGigabitEthernet1/1/1", 10000),
    ("site-a-core-01", "Te1/0/4", "TenGigabitEthernet1/0/4", "site-a-dist-02", "Te1/1/1", "TenGigabitEthernet1/1/1", 10000),
    ("site-a-core-02", "Te1/0/3", "TenGigabitEthernet1/0/3", "site-a-dist-01", "Te1/1/2", "TenGigabitEthernet1/1/2", 10000),
    ("site-a-core-02", "Te1/0/4", "TenGigabitEthernet1/0/4", "site-a-dist-02", "Te1/1/2", "TenGigabitEthernet1/1/2", 10000),
    # Site A: Dist-to-Dist (1)
    ("site-a-dist-01", "Te1/1/3", "TenGigabitEthernet1/1/3", "site-a-dist-02", "Te1/1/3", "TenGigabitEthernet1/1/3", 10000),
    # Site A: Dist-to-Access dual-homed (8)
    ("site-a-dist-01", "Gi1/0/1", "GigabitEthernet1/0/1", "site-a-acc-01", "Gi1/1/1", "GigabitEthernet1/1/1", 1000),
    ("site-a-dist-01", "Gi1/0/2", "GigabitEthernet1/0/2", "site-a-acc-02", "Gi1/1/1", "GigabitEthernet1/1/1", 1000),
    ("site-a-dist-01", "Gi1/0/3", "GigabitEthernet1/0/3", "site-a-acc-03", "Gi1/1/1", "GigabitEthernet1/1/1", 1000),
    ("site-a-dist-01", "Gi1/0/4", "GigabitEthernet1/0/4", "site-a-acc-04", "Gi1/1/1", "GigabitEthernet1/1/1", 1000),
    ("site-a-dist-02", "Gi1/0/1", "GigabitEthernet1/0/1", "site-a-acc-01", "Gi1/1/2", "GigabitEthernet1/1/2", 1000),
    ("site-a-dist-02", "Gi1/0/2", "GigabitEthernet1/0/2", "site-a-acc-02", "Gi1/1/2", "GigabitEthernet1/1/2", 1000),
    ("site-a-dist-02", "Gi1/0/3", "GigabitEthernet1/0/3", "site-a-acc-03", "Gi1/1/2", "GigabitEthernet1/1/2", 1000),
    ("site-a-dist-02", "Gi1/0/4", "GigabitEthernet1/0/4", "site-a-acc-04", "Gi1/1/2", "GigabitEthernet1/1/2", 1000),
    # Site A: Access-to-AP (5)
    ("site-a-acc-01", "Gi1/0/1", "GigabitEthernet1/0/1", "site-a-ap-01", "eth0", "eth0", 1000),
    ("site-a-acc-01", "Gi1/0/2", "GigabitEthernet1/0/2", "site-a-ap-02", "eth0", "eth0", 1000),
    ("site-a-acc-02", "Gi1/0/1", "GigabitEthernet1/0/1", "site-a-ap-03", "eth0", "eth0", 1000),
    ("site-a-acc-03", "Gi1/0/1", "GigabitEthernet1/0/1", "site-a-ap-04", "eth0", "eth0", 1000),
    ("site-a-acc-04", "Gi1/0/1", "GigabitEthernet1/0/1", "site-a-ap-05", "eth0", "eth0", 1000),

    # Site B: Core-to-Core (1)
    ("site-b-core-01", "Te1/0/2", "TenGigabitEthernet1/0/2", "site-b-core-02", "Te1/0/2", "TenGigabitEthernet1/0/2", 10000),
    # Site B: Core-to-Dist full mesh (4)
    ("site-b-core-01", "Te1/0/3", "TenGigabitEthernet1/0/3", "site-b-dist-01", "Te1/1/1", "TenGigabitEthernet1/1/1", 10000),
    ("site-b-core-01", "Te1/0/4", "TenGigabitEthernet1/0/4", "site-b-dist-02", "Te1/1/1", "TenGigabitEthernet1/1/1", 10000),
    ("site-b-core-02", "Te1/0/3", "TenGigabitEthernet1/0/3", "site-b-dist-01", "Te1/1/2", "TenGigabitEthernet1/1/2", 10000),
    ("site-b-core-02", "Te1/0/4", "TenGigabitEthernet1/0/4", "site-b-dist-02", "Te1/1/2", "TenGigabitEthernet1/1/2", 10000),
    # Site B: Dist-to-Dist (1)
    ("site-b-dist-01", "Te1/1/3", "TenGigabitEthernet1/1/3", "site-b-dist-02", "Te1/1/3", "TenGigabitEthernet1/1/3", 10000),
    # Site B: Dist-to-Access dual-homed (8)
    ("site-b-dist-01", "Gi1/0/1", "GigabitEthernet1/0/1", "site-b-acc-01", "Gi1/1/1", "GigabitEthernet1/1/1", 1000),
    ("site-b-dist-01", "Gi1/0/2", "GigabitEthernet1/0/2", "site-b-acc-02", "Gi1/1/1", "GigabitEthernet1/1/1", 1000),
    ("site-b-dist-01", "Gi1/0/3", "GigabitEthernet1/0/3", "site-b-acc-03", "Gi1/1/1", "GigabitEthernet1/1/1", 1000),
    ("site-b-dist-01", "Gi1/0/4", "GigabitEthernet1/0/4", "site-b-acc-04", "Gi1/1/1", "GigabitEthernet1/1/1", 1000),
    ("site-b-dist-02", "Gi1/0/1", "GigabitEthernet1/0/1", "site-b-acc-01", "Gi1/1/2", "GigabitEthernet1/1/2", 1000),
    ("site-b-dist-02", "Gi1/0/2", "GigabitEthernet1/0/2", "site-b-acc-02", "Gi1/1/2", "GigabitEthernet1/1/2", 1000),
    ("site-b-dist-02", "Gi1/0/3", "GigabitEthernet1/0/3", "site-b-acc-03", "Gi1/1/2", "GigabitEthernet1/1/2", 1000),
    ("site-b-dist-02", "Gi1/0/4", "GigabitEthernet1/0/4", "site-b-acc-04", "Gi1/1/2", "GigabitEthernet1/1/2", 1000),
    # Site B: Access-to-AP (4)
    ("site-b-acc-01", "Gi1/0/1", "GigabitEthernet1/0/1", "site-b-ap-01", "eth0", "eth0", 1000),
    ("site-b-acc-02", "Gi1/0/1", "GigabitEthernet1/0/1", "site-b-ap-02", "eth0", "eth0", 1000),
    ("site-b-acc-03", "Gi1/0/1", "GigabitEthernet1/0/1", "site-b-ap-03", "eth0", "eth0", 1000),
    ("site-b-acc-04", "Gi1/0/1", "GigabitEthernet1/0/1", "site-b-ap-04", "eth0", "eth0", 1000),
]

DEFAULT_SIM_COMMUNITY_PLACEHOLDER = "$" + "{SIM_SNMP_COMMUNITY:-public}"


def deterministic_mac(seed: str) -> bytes:
    """Return a deterministic locally-administered unicast MAC address."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return bytes([0x02, 0x53, 0x49, digest[0], digest[1], digest[2]])


@dataclass
class SimInterface:
    ifindex: int
    short_name: str
    full_name: str
    speed_mbps: int
    mac: bytes
    peer_name: str
    peer_short_port: str
    peer_full_port: str
    peer_ip: str
    peer_platform: str
    peer_sys_descr: str
    peer_chassis_mac: bytes
    spare: bool = False  # unused access port; /warn sets it enabled-but-down
    in_octets: float = 0.0
    out_octets: float = 0.0
    in_pkts: float = 0.0
    out_pkts: float = 0.0
    base_bps: float = 12_000_000.0


@dataclass
class SimDevice:
    name: str
    site: str
    tier: str
    ip: str
    platform: str
    sys_descr: str
    chassis_mac: bytes
    cdp: bool = True
    lldp: bool = True
    up: bool = True
    warn: bool = False
    boot_time: float = field(default_factory=time.monotonic)
    last_tick: float = field(default_factory=time.monotonic)
    interfaces: list[SimInterface] = field(default_factory=list)


def build_devices(subnet_prefix: str = "172.30.200") -> dict[str, SimDevice]:
    """Instantiate all 25 SimDevice objects with symmetric interfaces/neighbors."""
    devices: dict[str, SimDevice] = {}
    now = time.monotonic()
    for spec in DEVICE_SPECS:
        name = spec["name"]
        ip = f"{subnet_prefix}.{spec['octet']}"
        devices[name] = SimDevice(
            name=name,
            site=spec["site"],
            tier=spec["tier"],
            ip=ip,
            platform=spec["platform"],
            sys_descr=spec["sys_descr"],
            chassis_mac=deterministic_mac(f"chassis:{name}"),
            cdp=bool(spec.get("cdp", True)),
            lldp=bool(spec.get("lldp", True)),
            up=True,
            boot_time=now - (3600 + spec["octet"] * 137),
            last_tick=now,
        )

    rate_by_tier = {"core": 85_000_000.0, "dist": 35_000_000.0, "access": 12_000_000.0, "ap": 6_000_000.0}

    def add_if(local: SimDevice, short_p: str, full_p: str, remote: SimDevice, r_short: str, r_full: str, speed: int) -> None:
        idx = len(local.interfaces) + 1
        h = int.from_bytes(hashlib.sha256(f"{local.name}:{short_p}".encode()).digest()[:4], "big")
        base_bps = rate_by_tier.get(local.tier, 10_000_000.0) * (0.7 + (h % 60) / 100.0)
        local.interfaces.append(
            SimInterface(
                ifindex=idx,
                short_name=short_p,
                full_name=full_p,
                speed_mbps=speed,
                mac=deterministic_mac(f"if:{local.name}:{short_p}"),
                peer_name=remote.name,
                peer_short_port=r_short,
                peer_full_port=r_full,
                peer_ip=remote.ip,
                peer_platform=remote.platform,
                peer_sys_descr=remote.sys_descr,
                peer_chassis_mac=remote.chassis_mac,
                in_octets=float((h % 500_000_000) + 10_000_000),
                out_octets=float(((h >> 3) % 500_000_000) + 10_000_000),
                in_pkts=float((h % 500_000) + 10_000),
                out_pkts=float(((h >> 3) % 500_000) + 10_000),
                base_bps=base_bps,
            )
        )

    for a_name, a_short, a_full, b_name, b_short, b_full, speed in LINK_SPECS:
        dev_a = devices[a_name]
        dev_b = devices[b_name]
        add_if(dev_a, a_short, a_full, dev_b, b_short, b_full, speed)
        add_if(dev_b, b_short, b_full, dev_a, a_short, a_full, speed)

    # One unused access port per device (no neighbour, not advertised via CDP/LLDP).
    # It is admin up / oper up normally; POST /warn makes it admin up / oper down.
    for dev in devices.values():
        if dev.tier == "ap":
            short_p, full_p = "eth1", "eth1"
        elif dev.tier == "access":
            short_p, full_p = "Gi1/0/48", "GigabitEthernet1/0/48"
        else:
            short_p, full_p = "Gi1/0/48", "GigabitEthernet1/0/48"
        dev.interfaces.append(
            SimInterface(
                ifindex=len(dev.interfaces) + 1,
                short_name=short_p,
                full_name=full_p,
                speed_mbps=1000,
                mac=deterministic_mac(f"if:{dev.name}:{short_p}"),
                peer_name="",
                peer_short_port="",
                peer_full_port="",
                peer_ip="0.0.0.0",
                peer_platform="",
                peer_sys_descr="",
                peer_chassis_mac=b"",
                spare=True,
            )
        )

    return devices


def write_devices_sim_yaml(
    devices: dict[str, SimDevice],
    path: Path,
    port: int = 161,
    community: str = DEFAULT_SIM_COMMUNITY_PLACEHOLDER,
) -> None:
    """Write a devices.sim.yaml seed file that cdp_poller.py loads via EXTRA_DEVICES_YAML."""
    lines = [
        "# Auto-generated seed inventory for the optional simulated network.",
        "# Loaded alongside your real devices.yaml via EXTRA_DEVICES_YAML.",
        "# Do not overwrite your real devices.yaml with this file.",
        "defaults:",
        "  snmp:",
        "    version: 2c",
        f"    community: {community}",
        "    timeout: 2",
        "    retries: 1",
        "devices:",
    ]
    for dev in devices.values():
        host = f"{dev.ip}:{port}" if port != 161 else dev.ip
        lines.append(f"  - name: {dev.name}")
        lines.append(f"    host: {host}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Per-device MIB builder
# ---------------------------------------------------------------------------

def _advance_counters(dev: SimDevice, all_devices: dict[str, SimDevice], now: float) -> None:
    dt = now - dev.last_tick
    if dt <= 0:
        return
    dev.last_tick = now
    if not dev.up:
        return
    for iface in dev.interfaces:
        peer = all_devices.get(iface.peer_name)
        if peer is not None and not peer.up:
            continue
        delta_bytes = (iface.base_bps / 8.0) * dt
        iface.in_octets += delta_bytes * 0.95
        iface.out_octets += delta_bytes * 1.05
        iface.in_pkts += max(1.0, (delta_bytes * 0.95) / 850.0)
        iface.out_pkts += max(1.0, (delta_bytes * 1.05) / 850.0)


def build_device_mib(
    dev: SimDevice,
    all_devices: dict[str, SimDevice],
    now: float | None = None,
) -> tuple[list[tuple[int, ...]], dict[tuple[int, ...], tuple[int, Any]]]:
    """Build a sorted MIB dict for one simulated device at the current instant."""
    if now is None:
        now = time.monotonic()
    _advance_counters(dev, all_devices, now)

    mib: dict[tuple[int, ...], tuple[int, Any]] = {}
    uptime_ticks = max(1, int((now - dev.boot_time) * 100))

    # MIB-II system
    mib[oid_of("1.3.6.1.2.1.1.1.0")] = (T_OCTETSTR, dev.sys_descr)
    mib[oid_of("1.3.6.1.2.1.1.2.0")] = (T_OID, oid_of("1.3.6.1.4.1.9.1.2494"))
    mib[oid_of("1.3.6.1.2.1.1.3.0")] = (T_TIMETICKS, uptime_ticks)
    mib[oid_of("1.3.6.1.2.1.1.4.0")] = (T_OCTETSTR, "netops-sim@example.invalid")
    mib[oid_of("1.3.6.1.2.1.1.5.0")] = (T_OCTETSTR, dev.name)
    mib[oid_of("1.3.6.1.2.1.1.6.0")] = (T_OCTETSTR, f"{dev.site.upper()} Lab (Simulated)")
    mib[oid_of("1.3.6.1.2.1.1.7.0")] = (T_INTEGER, 6)

    # IF-MIB ifNumber + ifTable + ifXTable
    mib[oid_of("1.3.6.1.2.1.2.1.0")] = (T_INTEGER, len(dev.interfaces))
    for iface in dev.interfaces:
        i = iface.ifindex
        peer = all_devices.get(iface.peer_name)
        if iface.spare:
            oper = 2 if dev.warn else 1
        else:
            oper = 1 if (peer is None or peer.up) else 2
        speed32 = min(iface.speed_mbps * 1_000_000, 0xFFFFFFFF)

        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 1, i)] = (T_INTEGER, i)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 2, i)] = (T_OCTETSTR, iface.full_name)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 3, i)] = (T_INTEGER, 6)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 4, i)] = (T_INTEGER, 1500)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 5, i)] = (T_GAUGE32, speed32)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 6, i)] = (T_OCTETSTR, iface.mac)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 7, i)] = (T_INTEGER, 1)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 8, i)] = (T_INTEGER, oper)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 10, i)] = (T_COUNTER32, int(iface.in_octets) & 0xFFFFFFFF)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 11, i)] = (T_COUNTER32, int(iface.in_pkts) & 0xFFFFFFFF)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 16, i)] = (T_COUNTER32, int(iface.out_octets) & 0xFFFFFFFF)
        mib[(1, 3, 6, 1, 2, 1, 2, 2, 1, 17, i)] = (T_COUNTER32, int(iface.out_pkts) & 0xFFFFFFFF)

        # ifXTable
        mib[(1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 1, i)] = (T_OCTETSTR, iface.short_name)
        mib[(1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 6, i)] = (T_COUNTER64, int(iface.in_octets))
        mib[(1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 10, i)] = (T_COUNTER64, int(iface.out_octets))
        mib[(1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 15, i)] = (T_GAUGE32, iface.speed_mbps)
        mib[(1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 18, i)] = (T_OCTETSTR, f"to {iface.peer_name} {iface.peer_short_port}")

    # CISCO-CDP-MIB
    if dev.cdp:
        mib[oid_of("1.3.6.1.4.1.9.9.23.1.3.4.0")] = (T_OCTETSTR, dev.name)
        for iface in dev.interfaces:
            if iface.spare:
                continue
            i = iface.ifindex
            dev_idx = 1
            mib[(1, 3, 6, 1, 4, 1, 9, 9, 23, 1, 2, 1, 1, 3, i, dev_idx)] = (T_INTEGER, 1)
            mib[(1, 3, 6, 1, 4, 1, 9, 9, 23, 1, 2, 1, 1, 4, i, dev_idx)] = (T_OCTETSTR, socket.inet_aton(iface.peer_ip))
            mib[(1, 3, 6, 1, 4, 1, 9, 9, 23, 1, 2, 1, 1, 6, i, dev_idx)] = (T_OCTETSTR, iface.peer_name)
            mib[(1, 3, 6, 1, 4, 1, 9, 9, 23, 1, 2, 1, 1, 7, i, dev_idx)] = (T_OCTETSTR, iface.peer_full_port)
            mib[(1, 3, 6, 1, 4, 1, 9, 9, 23, 1, 2, 1, 1, 8, i, dev_idx)] = (T_OCTETSTR, iface.peer_platform)

    # LLDP-MIB
    if dev.lldp:
        mib[(1, 0, 8802, 1, 1, 2, 1, 3, 2, 0)] = (T_OCTETSTR, dev.chassis_mac)
        mib[(1, 0, 8802, 1, 1, 2, 1, 3, 3, 0)] = (T_OCTETSTR, dev.name)
        for iface in dev.interfaces:
            i = iface.ifindex
            mib[(1, 0, 8802, 1, 1, 2, 1, 3, 7, 1, 3, i)] = (T_OCTETSTR, iface.short_name)
            mib[(1, 0, 8802, 1, 1, 2, 1, 3, 7, 1, 4, i)] = (T_OCTETSTR, iface.full_name)
            if iface.spare:
                continue
            mib[(1, 0, 8802, 1, 1, 2, 1, 4, 1, 1, 5, 0, i, 1)] = (T_OCTETSTR, iface.peer_chassis_mac)
            mib[(1, 0, 8802, 1, 1, 2, 1, 4, 1, 1, 7, 0, i, 1)] = (T_OCTETSTR, iface.peer_short_port)
            mib[(1, 0, 8802, 1, 1, 2, 1, 4, 1, 1, 8, 0, i, 1)] = (T_OCTETSTR, iface.peer_full_port)
            mib[(1, 0, 8802, 1, 1, 2, 1, 4, 1, 1, 9, 0, i, 1)] = (T_OCTETSTR, iface.peer_name)
            mib[(1, 0, 8802, 1, 1, 2, 1, 4, 1, 1, 10, 0, i, 1)] = (T_OCTETSTR, iface.peer_sys_descr)

    keys = sorted(mib.keys())
    return keys, mib


def handle_snmp_packet(
    packet: bytes,
    dev: SimDevice,
    all_devices: dict[str, SimDevice],
    community: bytes,
) -> bytes | None:
    if not dev.up:
        return None
    try:
        req = decode_snmp_request(packet)
    except BERError:
        return None
    if req["version"] not in (0, 1):
        return None
    if req["community"] != community:
        return None

    keys, mib = build_device_mib(dev, all_devices)
    pdu_type = req["pdu_type"]
    out_vbs: list[bytes] = []

    if pdu_type == PDU_GET:
        for oid in req["varbinds"]:
            if oid in mib:
                tag, val = mib[oid]
                out_vbs.append(encode_varbind(oid, tag, val))
            else:
                out_vbs.append(encode_varbind(oid, T_NO_SUCH_INST, None))
    elif pdu_type == PDU_GETNEXT:
        for oid in req["varbinds"]:
            pos = bisect.bisect_right(keys, oid)
            if pos < len(keys):
                nxt = keys[pos]
                tag, val = mib[nxt]
                out_vbs.append(encode_varbind(nxt, tag, val))
            else:
                out_vbs.append(encode_varbind(oid, T_END_OF_MIB, None))
    elif pdu_type == PDU_GETBULK:
        non_rep = max(0, min(req["f1"], len(req["varbinds"])))
        max_rep = max(0, min(req["f2"], 50))
        for oid in req["varbinds"][:non_rep]:
            pos = bisect.bisect_right(keys, oid)
            if pos < len(keys):
                nxt = keys[pos]
                tag, val = mib[nxt]
                out_vbs.append(encode_varbind(nxt, tag, val))
            else:
                out_vbs.append(encode_varbind(oid, T_END_OF_MIB, None))
        rep_oids = list(req["varbinds"][non_rep:])
        if rep_oids and max_rep > 0:
            cur: list[tuple[int, ...] | None] = list(rep_oids)
            for _ in range(max_rep):
                next_cur: list[tuple[int, ...] | None] = []
                for oid in cur:
                    if oid is None:
                        next_cur.append(None)
                        continue
                    pos = bisect.bisect_right(keys, oid)
                    if pos < len(keys):
                        nxt = keys[pos]
                        tag, val = mib[nxt]
                        out_vbs.append(encode_varbind(nxt, tag, val))
                        next_cur.append(nxt)
                    else:
                        out_vbs.append(encode_varbind(oid, T_END_OF_MIB, None))
                        next_cur.append(None)
                if all(x is None for x in next_cur):
                    break
                cur = next_cur
    else:
        return None

    return encode_snmp_response(
        req["version"],
        req["community"],
        req["request_id"],
        0,
        0,
        out_vbs,
    )


# ---------------------------------------------------------------------------
# Multi-IP SNMP server + local HTTP control API
# ---------------------------------------------------------------------------

class SimServer:
    def __init__(
        self,
        devices: dict[str, SimDevice],
        port: int = 161,
        community: str = "public",
        control_host: str = "127.0.0.1",
        control_port: int = 8099,
    ) -> None:
        self.devices = devices
        self.port = port
        self.community = community.encode("utf-8")
        self.control_host = control_host
        self.control_port = control_port
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.selector = selectors.DefaultSelector()
        self.sockets: list[socket.socket] = []

    def set_state(self, target: str, up: bool) -> list[str]:
        """up: reachable and healthy (clears down and warn). down: stops answering SNMP."""
        target_l = target.strip().lower()
        changed: list[str] = []
        with self.lock:
            for dev in self.devices.values():
                if target_l == "all" or dev.name.lower() == target_l or dev.site.lower() == target_l:
                    dev.up = up
                    if up:
                        dev.warn = False
                    changed.append(dev.name)
        if changed:
            log.info("Set %s -> %s (%d device(s))", target, "UP" if up else "DOWN", len(changed))
        return changed

    def set_warn(self, target: str) -> list[str]:
        """Warning: device keeps answering SNMP, but its unused spare port goes
        admin up / oper down (ifOperStatus = 2). A down device stays down."""
        target_l = target.strip().lower()
        changed: list[str] = []
        with self.lock:
            for dev in self.devices.values():
                if target_l == "all" or dev.name.lower() == target_l or dev.site.lower() == target_l:
                    if dev.up:
                        dev.warn = True
                        changed.append(dev.name)
        if changed:
            log.info("Set %s -> WARN (%d device(s))", target, len(changed))
        return changed

    def status_payload(self) -> dict[str, Any]:
        with self.lock:
            rows = [
                {
                    "name": d.name,
                    "site": d.site,
                    "tier": d.tier,
                    "ip": d.ip,
                    "port": self.port,
                    "up": d.up,
                    "state": "DOWN" if not d.up else ("WARN" if d.warn else "UP"),
                    "interfaces": len(d.interfaces),
                }
                for d in self.devices.values()
            ]
        return {
            "total": len(rows),
            "up": sum(1 for r in rows if r["state"] == "UP"),
            "warn": sum(1 for r in rows if r["state"] == "WARN"),
            "down": sum(1 for r in rows if r["state"] == "DOWN"),
            "devices": rows,
        }

    def bind_sockets(self) -> None:
        for dev in self.devices.values():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((dev.ip, self.port))
            sock.setblocking(False)
            self.selector.register(sock, selectors.EVENT_READ, data=dev)
            self.sockets.append(sock)
        log.info("Bound %d SNMP v2c UDP sockets on port %d", len(self.sockets), self.port)

    def _start_control_http(self) -> ThreadingHTTPServer | None:
        if self.control_port <= 0:
            return None
        sim = self

        class ControlHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, indent=2).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                if self.path in ("/", "/status", "/health"):
                    self._json(200, sim.status_payload())
                else:
                    self._json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                parts = [p for p in self.path.strip("/").split("/") if p]
                if len(parts) == 2 and parts[0] == "warn":
                    changed = sim.set_warn(parts[1])
                    if not changed:
                        self._json(404, {"error": f"unknown device or site (or device is down): {parts[1]}"})
                        return
                    self._json(200, {"action": "warn", "target": parts[1], "changed": changed, "count": len(changed)})
                    return
                if len(parts) == 2 and parts[0] in ("up", "down"):
                    up = parts[0] == "up"
                    changed = sim.set_state(parts[1], up)
                    if not changed:
                        self._json(404, {"error": f"unknown device or site: {parts[1]}"})
                        return
                    self._json(200, {"action": parts[0], "target": parts[1], "changed": changed, "count": len(changed)})
                    return
                self._json(404, {"error": "use POST /down|warn|up/<device|site|all>"})

        httpd = ThreadingHTTPServer((self.control_host, self.control_port), ControlHandler)
        httpd.timeout = 0.5
        t = threading.Thread(target=self._serve_http, args=(httpd,), daemon=True)
        t.start()
        log.info("Control API listening on http://%s:%d", self.control_host, self.control_port)
        return httpd

    def _serve_http(self, httpd: ThreadingHTTPServer) -> None:
        try:
            while not self.stop_event.is_set():
                httpd.handle_request()
        finally:
            httpd.server_close()

    def serve_forever(self) -> None:
        self.bind_sockets()
        self._start_control_http()
        try:
            while not self.stop_event.is_set():
                events = self.selector.select(timeout=0.5)
                for key, _ in events:
                    sock: socket.socket = key.fileobj  # type: ignore[assignment]
                    dev: SimDevice = key.data
                    try:
                        data, addr = sock.recvfrom(65535)
                    except OSError:
                        continue
                    with self.lock:
                        resp = handle_snmp_packet(data, dev, self.devices, self.community)
                    if resp is not None:
                        try:
                            sock.sendto(resp, addr)
                        except OSError:
                            pass
        finally:
            self.close()

    def close(self) -> None:
        self.stop_event.set()
        for sock in self.sockets:
            try:
                self.selector.unregister(sock)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        self.sockets.clear()
        self.selector.close()


def ensure_interface_ips(devices: dict[str, SimDevice], iface: str = "eth0", prefix_len: int = 24) -> None:
    """Add secondary IPv4 addresses on iface inside a Docker container (requires NET_ADMIN)."""
    for dev in devices.values():
        cidr = f"{dev.ip}/{prefix_len}"
        res = subprocess.run(["ip", "addr", "replace", cidr, "dev", iface], capture_output=True, text=True)
        if res.returncode != 0:
            log.warning("ip addr replace %s dev %s failed: %s", cidr, iface, res.stderr.strip())
    log.info("Configured %d IPv4 addresses on %s", len(devices), iface)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="25-device SNMP v2c CDP/LLDP network simulator")
    parser.add_argument("--subnet-prefix", default=os.environ.get("SIM_SUBNET_PREFIX", "172.30.200"), help="First 3 octets (default 172.30.200)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("SIM_SNMP_PORT", "161")), help="UDP port (default 161)")
    parser.add_argument("--community", default=os.environ.get("SIM_SNMP_COMMUNITY", "public"), help="SNMP v2c community (default public)")
    parser.add_argument("--control-host", default=os.environ.get("SIM_CONTROL_HOST", "127.0.0.1"))
    parser.add_argument("--control-port", type=int, default=int(os.environ.get("SIM_CONTROL_PORT", "8099")))
    parser.add_argument("--bind-iface", default=os.environ.get("SIM_BIND_IFACE", ""), help="If set (e.g. eth0), add device IPs with ip addr replace")
    parser.add_argument("--write-devices-yaml", default=os.environ.get("SIM_WRITE_DEVICES_YAML", ""), help="Write devices.sim.yaml to this path before starting")
    parser.add_argument("--generate-only", action="store_true", help="Write devices.sim.yaml and exit")
    args = parser.parse_args(argv)

    devices = build_devices(args.subnet_prefix)
    if args.write_devices_yaml:
        write_devices_sim_yaml(
            devices,
            Path(args.write_devices_yaml),
            port=args.port,
            community=DEFAULT_SIM_COMMUNITY_PLACEHOLDER,
        )
        log.info("Wrote %s (%d devices)", args.write_devices_yaml, len(devices))
        if args.generate_only:
            return 0

    if args.bind_iface:
        ensure_interface_ips(devices, iface=args.bind_iface)

    server = SimServer(
        devices=devices,
        port=args.port,
        community=args.community,
        control_host=args.control_host,
        control_port=args.control_port,
    )

    def _stop(*_a: Any) -> None:
        server.stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
