#!/usr/bin/env python3
"""
CDP/LLDP topology poller for Grafana Node Graph.

Walks CISCO-CDP-MIB cdpCacheTable (and optionally LLDP-MIB lldpRemTable) on a
seed list of devices, plus IF-MIB interface names and operational status.
Writes Node Graph JSON and serves it over HTTP for the Grafana Infinity
data source.

SNMP is read-only. Credentials come from devices.yaml or environment
variables, never from this file.
"""

from __future__ import annotations

import argparse
import ipaddress
import concurrent.futures
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse
import urllib.error
import urllib.request

try:
    import yaml
except ImportError:  # pragma: no cover - installed in Docker / venv
    yaml = None  # type: ignore


log = logging.getLogger("cdp_poller")

# ---------------------------------------------------------------------------
# Verified OIDs
# ---------------------------------------------------------------------------

# SNMPv2-MIB
OID_SYS_DESCR = "1.3.6.1.2.1.1.1.0"
OID_SYS_NAME = "1.3.6.1.2.1.1.5.0"

# IF-MIB
OID_IF_DESCR = "1.3.6.1.2.1.2.2.1.2"       # ifDescr  (ifTable)
OID_IF_OPER = "1.3.6.1.2.1.2.2.1.8"        # ifOperStatus (ifTable)
OID_IF_ADMIN = "1.3.6.1.2.1.2.2.1.7"       # ifAdminStatus (ifTable): 1=up, 2=down, 3=testing
OID_IF_NAME = "1.3.6.1.2.1.31.1.1.1.1"     # ifName (ifXTable)

# CISCO-CDP-MIB cdpCacheTable 1.3.6.1.4.1.9.9.23.1.2.1
# Indexed by cdpCacheIfIndex, cdpCacheDeviceIndex
OID_CDP_ADDR_TYPE = "1.3.6.1.4.1.9.9.23.1.2.1.1.3"   # cdpCacheAddressType
OID_CDP_ADDRESS = "1.3.6.1.4.1.9.9.23.1.2.1.1.4"     # cdpCacheAddress
OID_CDP_DEVICE_ID = "1.3.6.1.4.1.9.9.23.1.2.1.1.6"   # cdpCacheDeviceId
OID_CDP_DEVICE_PORT = "1.3.6.1.4.1.9.9.23.1.2.1.1.7" # cdpCacheDevicePort
OID_CDP_PLATFORM = "1.3.6.1.4.1.9.9.23.1.2.1.1.8"    # cdpCachePlatform
OID_CDP_GLOBAL_DEVICE_ID = "1.3.6.1.4.1.9.9.23.1.3.4.0"  # cdpGlobalDeviceId

# LLDP-MIB lldpRemTable 1.0.8802.1.1.2.1.4.1
# Indexed by lldpRemTimeMark, lldpRemLocalPortNum, lldpRemIndex
OID_LLDP_REM_CHASSIS_ID = "1.0.8802.1.1.2.1.4.1.1.5"
OID_LLDP_REM_PORT_ID = "1.0.8802.1.1.2.1.4.1.1.7"
OID_LLDP_REM_PORT_DESC = "1.0.8802.1.1.2.1.4.1.1.8"
OID_LLDP_REM_SYS_NAME = "1.0.8802.1.1.2.1.4.1.1.9"
OID_LLDP_REM_SYS_DESC = "1.0.8802.1.1.2.1.4.1.1.10"
# lldpLocPortTable, indexed by lldpLocPortNum
OID_LLDP_LOC_PORT_ID = "1.0.8802.1.1.2.1.3.7.1.3"
OID_LLDP_LOC_PORT_DESC = "1.0.8802.1.1.2.1.3.7.1.4"

# ifOperStatus (IF-MIB)
IF_OPER = {
    1: "up",
    2: "down",
    3: "testing",
    4: "unknown",
    5: "dormant",
    6: "notPresent",
    7: "lowerLayerDown",
}

# Grafana-ish palette (HTML colors accepted by Node Graph `color` field)
COLOR_UP = "#73BF69"
COLOR_DOWN = "#F2495C"
COLOR_UNMANAGED = "#8E8E8E"
COLOR_WARN = "#FADE2A"  # Grafana yellow ring: reachable device with a down/degraded port or link.
# Grafana 12.4 Node Graph paints `color` as the outer ring only. Node fill comes
# from `highlighted`: false keeps the dark panel background (readable text);
# true fills the circle with hardcoded #a00 red. Warning nodes must stay
# unhighlighted so they read as yellow/amber, not red-centered like Down.

# Cisco short <-> long interface prefixes used when deduping links
_PORT_ABBREV = [
    ("TwentyFiveGigE", "Twe"),
    ("TwentyFiveGigabitEthernet", "Twe"),
    ("FortyGigabitEthernet", "Fo"),
    ("HundredGigE", "Hu"),
    ("HundredGigabitEthernet", "Hu"),
    ("TenGigabitEthernet", "Te"),
    ("GigabitEthernet", "Gi"),
    ("FastEthernet", "Fa"),
    ("Ethernet", "Eth"),
    ("Port-channel", "Po"),
    ("port-channel", "Po"),
    ("Loopback", "Lo"),
    ("Management", "Mgmt"),
    ("Vlan", "Vl"),
]


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class SnmpCreds:
    version: str = "2c"
    community: str = "public"
    timeout: float = 3.0
    retries: int = 1
    # SNMPv3
    user: str = ""
    level: str = "authPriv"  # noAuthNoPriv, authNoPriv, authPriv
    auth_protocol: str = "SHA"
    auth_key: str = ""
    priv_protocol: str = "AES"
    priv_key: str = ""

    @classmethod
    def from_dict(cls, data: dict | None, defaults: "SnmpCreds | None" = None) -> "SnmpCreds":
        base = asdict(defaults) if defaults else asdict(cls())
        if data:
            # Map yaml keys (auth_key etc.) over the dataclass fields
            for k, v in data.items():
                if k in base and v is not None:
                    base[k] = v
        # Expand ${ENV} placeholders
        for k, v in list(base.items()):
            if isinstance(v, str):
                base[k] = expand_env(v)
        return cls(**base)


@dataclass
class SeedDevice:
    name: str
    host: str
    creds: SnmpCreds
    probe_ping: bool = False


@dataclass
class Neighbor:
    protocol: str  # CDP or LLDP
    local_ifindex: int | None
    local_port: str
    remote_id: str
    remote_port: str
    remote_address: str = ""
    remote_platform: str = ""
    # LLDP only: lldpRemChassisId / lldpRemPortId as read (text, hex dump, or raw octets)
    remote_chassis_id: Any = ""
    remote_port_id: Any = ""
    # True when this sighting was restored from the last-known topology cache
    cached: bool = False


@dataclass
class DeviceSnapshot:
    seed_name: str
    host: str
    reachable: bool
    sys_name: str = ""
    sys_descr: str = ""
    cdp_device_id: str = ""
    interfaces: dict[int, str] = field(default_factory=dict)  # ifIndex -> ifName
    oper_status: dict[int, int] = field(default_factory=dict)  # ifIndex -> ifOperStatus
    admin_status: dict[int, int] = field(default_factory=dict)  # ifIndex -> ifAdminStatus
    neighbors: list[Neighbor] = field(default_factory=list)
    error: str = ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def expand_env(value: str) -> str:
    """Replace ${VAR}, ${VAR:-default}, and $VAR from the environment."""
    if not isinstance(value, str):
        return value

    def repl_default(match: re.Match) -> str:
        val = os.environ.get(match.group(1))
        return val if val else match.group(2)

    def repl(match: re.Match) -> str:
        return os.environ.get(match.group(1), match.group(0))

    value = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}", repl_default, value)
    value = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", repl, value)
    value = re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*)", repl, value)
    return value


def normalize_oid(oid: str) -> str:
    return oid.lstrip(".")


def oid_suffix(oid: str, prefix: str) -> str | None:
    oid_n = normalize_oid(oid)
    pre = normalize_oid(prefix)
    if oid_n == pre:
        return ""
    if oid_n.startswith(pre + "."):
        return oid_n[len(pre) + 1 :]
    return None


def decode_cdp_address(value: Any, address_type: Any = 1) -> str:
    """Decode cdpCacheAddress. Type 1 (ip) is a 4-byte IPv4 OCTET STRING."""
    # Already-printed dotted or IPv6 strings must not be treated as raw octets.
    if not isinstance(value, (bytes, bytearray, list, tuple)):
        text = _as_text(value)
        if _looks_like_ip(text):
            return text
    raw = _as_bytes(value)
    try:
        typ = int(str(address_type).split("(")[-1].rstrip(")") or address_type)
    except (TypeError, ValueError):
        typ = 1
    if typ == 1 and len(raw) == 4:
        return str(ipaddress.IPv4Address(raw))
    if typ == 1 and len(raw) >= 4 and not isinstance(value, str):
        return str(ipaddress.IPv4Address(raw[:4]))
    if len(raw) == 16:
        try:
            return str(ipaddress.IPv6Address(raw))
        except Exception:
            pass
    text = _as_text(value)
    return text if _looks_like_ip(text) else ""


def _as_bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], int):
        return bytes(value)
    text = str(value).strip()
    # Hex-STRING: "C0 A8 01 01" or "c0:a8:01:01"
    hexish = text.replace(" ", "").replace(":", "").replace("-", "")
    if hexish and len(hexish) % 2 == 0 and re.fullmatch(r"[0-9A-Fa-f]+", hexish):
        # Avoid treating short ASCII strings like "Gi" as hex; require >= 4 bytes
        # except when it is clearly a spaced/colon hex dump.
        if (" " in text or ":" in text or "-" in text) or len(hexish) >= 8:
            try:
                return bytes.fromhex(hexish)
            except ValueError:
                pass
    return text.encode("latin-1", errors="replace")


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8", errors="replace").strip().strip('"')
        except Exception:
            return value.hex()
    return str(value).strip().strip('"')


def _looks_like_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except Exception:
        return False


def if_oper_status_label(code: Any) -> str:
    try:
        # Accept "up(1)", "1", 1
        if isinstance(code, str):
            m = re.search(r"(\d+)", code)
            if m:
                code = int(m.group(1))
            elif code.lower() in {v.lower() for v in IF_OPER.values()}:
                return code.lower() if code.lower() != "lowerlayerdown" else "lowerLayerDown"
        code_i = int(code)
    except (TypeError, ValueError):
        return "unknown"
    return IF_OPER.get(code_i, f"unknown({code_i})")


def is_oper_up(code: Any) -> bool:
    return if_oper_status_label(code) == "up"


def normalize_device_id(name: str) -> str:
    """Lowercase, strip domain and common CDP serial wrappers for matching."""
    if not name:
        return ""
    text = name.strip().strip('"')
    # "switch.example.net(FDO1234)" or "switch(FDO1234)"
    text = re.sub(r"\([^)]*\)\s*$", "", text).strip()
    text = text.lower()
    if "." in text and not _looks_like_ip(text):
        text = text.split(".", 1)[0]
    return text


def normalize_port(name: str) -> str:
    """Canonical short form so Gi1/0/1 matches GigabitEthernet1/0/1."""
    if not name:
        return ""
    text = name.strip().strip('"')
    text = re.sub(r"\s+", "", text)
    for long, short in _PORT_ABBREV:
        if text.lower().startswith(long.lower()):
            rest = text[len(long) :]
            return f"{short}{rest}"
    return text


def port_match_key(name: str) -> str:
    """Case-insensitive port key: fa1 == Fa1 == fastethernet1 == FastEthernet1."""
    text = normalize_port(name)
    if not text:
        return ""
    low = text.lower()
    for _long, short in _PORT_ABBREV:
        sl = short.lower()
        if low.startswith(sl) and len(low) > len(sl) and (low[len(sl)].isdigit() or low[len(sl)] == "/"):
            return sl + low[len(sl):]
    return low


def edge_pair_key(node_a: str, port_a: str, node_b: str, port_b: str) -> tuple[str, str, str, str]:
    """Order a bidirectional link so A--B and B--A collapse to one edge.

    The key always uses normalized port names (Gi1/0/1 == GigabitEthernet1/0/1).
    """
    left = (node_a, normalize_port(port_a) or port_a)
    right = (node_b, normalize_port(port_b) or port_b)
    if left <= right:
        return (left[0], left[1], right[0], right[1])
    return (right[0], right[1], left[0], left[1])


def prefer_port_label(current: str, candidate: str) -> str:
    """Keep the more readable of two names for the same port."""
    if not current:
        return candidate
    if not candidate:
        return current
    if len(candidate) > len(current):
        return candidate
    return current


def expand_int_enum(value: Any) -> int | None:
    try:
        if isinstance(value, int):
            return value
        text = str(value)
        m = re.search(r"(\d+)", text)
        return int(m.group(1)) if m else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# SNMP backends
# ---------------------------------------------------------------------------

class SnmpError(Exception):
    pass


class SnmpBackend:
    name = "base"

    def get(self, host: str, creds: SnmpCreds, oids: list[str]) -> dict[str, Any]:
        raise NotImplementedError

    def walk(self, host: str, creds: SnmpCreds, oid: str) -> dict[str, Any]:
        raise NotImplementedError


def parse_snmp_assignment(line: str) -> tuple[str, Any] | None:
    """Parse one net-snmp snmpget/snmpwalk assignment line."""
    line = line.strip()
    if not line or line.startswith("Timeout") or "No Response" in line:
        return None
    if "No Such" in line or "end of MIB" in line.lower():
        return None
    if " = " not in line:
        return None
    oid, rest = line.split(" = ", 1)
    oid = normalize_oid(oid.strip())
    rest = rest.strip()
    if ": " in rest:
        typ, val = rest.split(": ", 1)
        typ = typ.strip()
        val = val.strip()
        if typ in {"STRING", "OCTETSTR", "Hex-STRING", "Hex-STRING", "Opaque"}:
            if typ == "Hex-STRING" or typ == "Hex-STRING":
                return oid, val
            return oid, val.strip('"')
        if typ in {"INTEGER", "Gauge32", "Counter32", "Counter64", "Gauge", "Timeticks", "Unsigned32"}:
            num = expand_int_enum(val)
            return oid, num if num is not None else val
        if typ in {"IpAddress", "Network Address"}:
            return oid, val
        if typ == "OID":
            return oid, val
        return oid, val.strip('"')
    return oid, rest.strip('"')


def parse_snmp_output(text: str) -> dict[str, Any]:
    """Parse multi-line net-snmp output, joining wrapped STRING values."""
    results: dict[str, Any] = {}
    current_oid: str | None = None
    current_chunks: list[str] = []

    def flush() -> None:
        nonlocal current_oid, current_chunks
        if current_oid is None:
            return
        raw = " ".join(current_chunks).strip()
        parsed = parse_snmp_assignment(f"{current_oid} = {raw}") if " = " not in f"{current_oid} = {raw}" else parse_snmp_assignment(
            current_oid + " = " + raw
        )
        # current_oid is already numeric; reconstruct from stored typ/val line
        # We stored typ: val in chunks[0]...
        rebuilt = parse_snmp_assignment(f".{current_oid} = {raw}")
        if rebuilt:
            results[rebuilt[0]] = rebuilt[1]
        current_oid, current_chunks = None, []

    for line in text.splitlines():
        if re.match(r"^\.?[0-9]+(\.[0-9]+)*\s+=", line.strip()):
            flush()
            oid_part, rest = line.strip().split(" = ", 1)
            current_oid = normalize_oid(oid_part)
            current_chunks = [rest]
        elif current_oid is not None:
            current_chunks.append(line.strip())
    flush()
    return results


class NetSnmpBackend(SnmpBackend):
    """net-snmp CLI (snmpget / snmpwalk). Preferred in the Docker image."""

    name = "net-snmp"

    def _base_args(self, creds: SnmpCreds) -> list[str]:
        timeout = str(max(1, int(round(creds.timeout))))
        retries = str(max(0, int(creds.retries)))
        args = ["-On", "-t", timeout, "-r", retries]
        ver = str(creds.version).lower().replace("snmpv", "").replace("v", "")
        if ver in {"1"}:
            args += ["-v1", "-c", creds.community]
        elif ver in {"3"}:
            args += ["-v3", "-u", creds.user, "-l", creds.level]
            if creds.level.lower() != "noauthnopriv":
                args += ["-a", creds.auth_protocol, "-A", creds.auth_key]
            if creds.level.lower() == "authpriv":
                args += ["-x", creds.priv_protocol, "-X", creds.priv_key]
        else:
            args += ["-v2c", "-c", creds.community]
        return args

    def _run(self, tool: str, creds: SnmpCreds, host: str, oids: list[str]) -> dict[str, Any]:
        cmd = [tool, *self._base_args(creds), host, *oids]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(10.0, creds.timeout * (creds.retries + 2) + 5),
            )
        except FileNotFoundError as exc:
            raise SnmpError(
                "snmpget/snmpwalk not found. Install net-snmp (Debian: snmp) "
                "or pip install pysnmp."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise SnmpError(f"SNMP timeout talking to {host}") from exc
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        if proc.returncode != 0 and not proc.stdout.strip():
            err = (proc.stderr or proc.stdout or "SNMP failed").strip().splitlines()
            raise SnmpError(err[-1] if err else f"SNMP failed for {host}")
        return parse_snmp_output(proc.stdout or "")

    def get(self, host: str, creds: SnmpCreds, oids: list[str]) -> dict[str, Any]:
        return self._run("snmpget", creds, host, oids)

    def walk(self, host: str, creds: SnmpCreds, oid: str) -> dict[str, Any]:
        return self._run("snmpwalk", creds, host, [oid])


class PySnmpBackend(SnmpBackend):
    """Optional pysnmp backend. Used when the net-snmp CLI is not installed."""

    name = "pysnmp"

    def __init__(self) -> None:
        self._mode = None
        try:
            from pysnmp.hlapi import (  # type: ignore
                CommunityData,
                ContextData,
                ObjectIdentity,
                ObjectType,
                SnmpEngine,
                UdpTransportTarget,
                UsmUserData,
                getCmd,
                nextCmd,
                usmAesCfb128Protocol,
                usmHMACSHAAuthProtocol,
            )

            self._hlapi = {
                "CommunityData": CommunityData,
                "ContextData": ContextData,
                "ObjectIdentity": ObjectIdentity,
                "ObjectType": ObjectType,
                "SnmpEngine": SnmpEngine,
                "UdpTransportTarget": UdpTransportTarget,
                "UsmUserData": UsmUserData,
                "getCmd": getCmd,
                "nextCmd": nextCmd,
                "usmAesCfb128Protocol": usmAesCfb128Protocol,
                "usmHMACSHAAuthProtocol": usmHMACSHAAuthProtocol,
            }
            self._mode = "sync"
        except Exception as exc:  # pragma: no cover
            raise SnmpError(f"pysnmp is not available: {exc}") from exc

    def _auth(self, creds: SnmpCreds):
        ver = str(creds.version).lower().replace("snmpv", "").lower().lstrip("v")
        if ver == "3":
            kwargs: dict[str, Any] = {}
            if creds.auth_key:
                kwargs["authKey"] = creds.auth_key
                kwargs["authProtocol"] = self._hlapi["usmHMACSHAAuthProtocol"]
            if creds.priv_key:
                kwargs["privKey"] = creds.priv_key
                kwargs["privProtocol"] = self._hlapi["usmAesCfb128Protocol"]
            return self._hlapi["UsmUserData"](creds.user, **kwargs)
        mp = 0 if ver == "1" else 1
        return self._hlapi["CommunityData"](creds.community, mpModel=mp)

    def _target(self, host: str, creds: SnmpCreds):
        return self._hlapi["UdpTransportTarget"]((host, 161), timeout=creds.timeout, retries=creds.retries)

    def get(self, host: str, creds: SnmpCreds, oids: list[str]) -> dict[str, Any]:
        objs = [self._hlapi["ObjectType"](self._hlapi["ObjectIdentity"](o)) for o in oids]
        err_ind, err_stat, _err_idx, var_binds = self._hlapi["getCmd"](
            self._hlapi["SnmpEngine"](),
            self._auth(creds),
            self._target(host, creds),
            self._hlapi["ContextData"](),
            *objs,
        )
        if err_ind:
            raise SnmpError(str(err_ind))
        if err_stat:
            raise SnmpError(str(err_stat))
        return {normalize_oid(str(n)): _pysnmp_value(v) for n, v in var_binds}

    def walk(self, host: str, creds: SnmpCreds, oid: str) -> dict[str, Any]:
        results: dict[str, Any] = {}
        for (err_ind, err_stat, _err_idx, var_binds) in self._hlapi["nextCmd"](
            self._hlapi["SnmpEngine"](),
            self._auth(creds),
            self._target(host, creds),
            self._hlapi["ContextData"](),
            self._hlapi["ObjectType"](self._hlapi["ObjectIdentity"](oid)),
            lexicographicMode=False,
        ):
            if err_ind:
                raise SnmpError(str(err_ind))
            if err_stat:
                raise SnmpError(str(err_stat))
            for n, v in var_binds:
                results[normalize_oid(str(n))] = _pysnmp_value(v)
        return results


def _pysnmp_value(value: Any) -> Any:
    try:
        pretty = value.prettyPrint()
    except Exception:
        pretty = str(value)
    as_int = expand_int_enum(pretty)
    if as_int is not None and re.match(r"^-?\d+$", str(pretty).strip()):
        return as_int
    try:
        raw = bytes(value)
        if raw and not all(32 <= b < 127 or b in (9, 10, 13) for b in raw):
            return raw
    except Exception:
        pass
    return pretty.strip().strip('"')


class BuiltinSnmpBackend(SnmpBackend):
    """Pure-Python stdlib SNMP v2c backend (fallback when net-snmp and pysnmp are absent)."""

    name = "builtin"

    def __init__(self) -> None:
        self._req_id = 1000
        self._lock = threading.Lock()

    def _next_id(self) -> int:
        with self._lock:
            self._req_id = (self._req_id + 1) & 0x7FFFFFFF
            return self._req_id

    @staticmethod
    def _split_host_port(host: str) -> tuple[str, int]:
        if ":" in host and host.count(":") == 1:
            h, p_str = host.rsplit(":", 1)
            if p_str.isdigit():
                return h, int(p_str)
        return host, 161

    @staticmethod
    def _ber_len(n: int) -> bytes:
        if n < 0x80:
            return bytes([n])
        out: list[int] = []
        while n:
            out.insert(0, n & 0xFF)
            n >>= 8
        return bytes([0x80 | len(out)] + out)

    @classmethod
    def _tlv(cls, tag: int, payload: bytes) -> bytes:
        return bytes([tag]) + cls._ber_len(len(payload)) + payload

    @classmethod
    def _enc_int(cls, v: int) -> bytes:
        if v == 0:
            return cls._tlv(0x02, b"\x00")
        n = (v.bit_length() + 8) // 8
        b = v.to_bytes(n, "big", signed=True)
        while len(b) > 1 and ((b[0] == 0x00 and b[1] < 0x80) or (b[0] == 0xFF and b[1] >= 0x80)):
            b = b[1:]
        return cls._tlv(0x02, b)

    @classmethod
    def _enc_oid(cls, oid: str) -> bytes:
        parts = [int(x) for x in oid.strip(".").split(".") if x]
        if len(parts) < 2:
            parts += [0] * (2 - len(parts))
        subs = [parts[0] * 40 + parts[1]] + parts[2:]
        out = bytearray()
        for s in subs:
            chunk = [s & 0x7F]
            s >>= 7
            while s:
                chunk.insert(0, 0x80 | (s & 0x7F))
                s >>= 7
            out.extend(chunk)
        return cls._tlv(0x06, bytes(out))

    @staticmethod
    def _ber_read(buf: bytes, pos: int) -> tuple[int, bytes, int]:
        tag = buf[pos]
        pos += 1
        lb = buf[pos]
        pos += 1
        if lb < 0x80:
            length = lb
        else:
            n = lb & 0x7F
            length = int.from_bytes(buf[pos : pos + n], "big")
            pos += n
        return tag, buf[pos : pos + length], pos + length

    @staticmethod
    def _dec_oid(b: bytes) -> str:
        if not b:
            return ""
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
        return ".".join(str(x) for x in out)

    @classmethod
    def _dec_value(cls, tag: int, val: bytes) -> Any:
        if tag == 0x02:
            return int.from_bytes(val, "big", signed=True) if val else 0
        if tag in (0x41, 0x42, 0x43, 0x46):
            return int.from_bytes(val, "big", signed=False) if val else 0
        if tag == 0x40 and len(val) == 4:
            return ".".join(str(b) for b in val)
        if tag == 0x06:
            return cls._dec_oid(val)
        if tag == 0x04:
            try:
                text = val.decode("utf-8")
                if all(32 <= ord(ch) <= 126 or ch in "\r\n\t" for ch in text):
                    return text
            except UnicodeDecodeError:
                pass
            return val
        if tag in (0x05, 0x80, 0x81, 0x82):
            return None
        return val

    def _exchange(self, host: str, creds: SnmpCreds, pdu_type: int, oids: list[str]) -> list[tuple[str, int, Any]]:
        if creds.version == "3":
            raise SnmpError("Builtin SNMP backend only supports v2c; install net-snmp or pysnmp for v3")
        ip, port = self._split_host_port(host)
        rid = self._next_id()
        vbs = b"".join(self._tlv(0x30, self._enc_oid(o) + self._tlv(0x05, b"")) for o in oids)
        pdu = self._tlv(pdu_type, self._enc_int(rid) + self._enc_int(0) + self._enc_int(0) + self._tlv(0x30, vbs))
        pkt = self._tlv(0x30, self._enc_int(1) + self._tlv(0x04, creds.community.encode("utf-8")) + pdu)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(creds.timeout)
        try:
            last_err: Exception | None = None
            for _ in range(max(1, creds.retries + 1)):
                try:
                    sock.sendto(pkt, (ip, port))
                    data, _ = sock.recvfrom(65535)
                    break
                except OSError as exc:
                    last_err = exc
            else:
                raise SnmpError(f"SNMP timeout talking to {host}: {last_err}")
        finally:
            sock.close()

        _, body, _ = self._ber_read(data, 0)
        p = 0
        _, _, p = self._ber_read(body, p)
        _, _, p = self._ber_read(body, p)
        _, rpdu, _ = self._ber_read(body, p)
        q = 0
        _, _, q = self._ber_read(rpdu, q)
        _, es_b, q = self._ber_read(rpdu, q)
        _, _, q = self._ber_read(rpdu, q)
        _, vbl, _ = self._ber_read(rpdu, q)
        err_status = int.from_bytes(es_b, "big", signed=True) if es_b else 0
        if err_status != 0:
            raise SnmpError(f"SNMP errorStatus={err_status} from {host}")
        results: list[tuple[str, int, Any]] = []
        r = 0
        while r < len(vbl):
            _, vb, r = self._ber_read(vbl, r)
            _, ob, s = self._ber_read(vb, 0)
            vtag, vbytes, _ = self._ber_read(vb, s)
            results.append((self._dec_oid(ob), vtag, self._dec_value(vtag, vbytes)))
        return results

    def get(self, host: str, creds: SnmpCreds, oids: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for oid, tag, val in self._exchange(host, creds, 0xA0, oids):
            if tag not in (0x80, 0x81, 0x82):
                out[normalize_oid(oid)] = val
        return out

    def walk(self, host: str, creds: SnmpCreds, oid: str) -> dict[str, Any]:
        base = normalize_oid(oid)
        cur = base
        out: dict[str, Any] = {}
        for _ in range(10000):
            vbs = self._exchange(host, creds, 0xA1, [cur])
            if not vbs:
                break
            nxt, tag, val = vbs[0]
            nxt = normalize_oid(nxt)
            if tag in (0x80, 0x81, 0x82) or nxt == cur:
                break
            if not (nxt == base or nxt.startswith(base + ".")):
                break
            out[nxt] = val
            cur = nxt
        return out


def choose_backend(preferred: str | None = None) -> SnmpBackend:
    preferred = (preferred or os.environ.get("SNMP_BACKEND") or "auto").lower()
    if preferred in {"net-snmp", "snmp", "cli"}:
        return NetSnmpBackend()
    if preferred in {"pysnmp", "python"}:
        return PySnmpBackend()
    if preferred in {"builtin", "stdlib"}:
        return BuiltinSnmpBackend()
    # auto
    if subprocess.run(["which", "snmpwalk"], capture_output=True).returncode == 0:
        return NetSnmpBackend()
    try:
        return PySnmpBackend()
    except SnmpError:
        return BuiltinSnmpBackend()


# ---------------------------------------------------------------------------
# Walk parsing
# ---------------------------------------------------------------------------

def table_by_index(walk: dict[str, Any], column_oid: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for oid, val in walk.items():
        suffix = oid_suffix(oid, column_oid)
        if suffix is not None:
            out[suffix] = val
    return out


def _table_ifindex(key: str, column_oid: str) -> int | None:
    suffix = oid_suffix(key, column_oid)
    if suffix is None:
        # Already a suffix ("2") or a bare ifIndex
        parts = normalize_oid(str(key)).split(".")
        suffix = parts[-1] if parts else str(key)
    return expand_int_enum(suffix.split(".")[0])


def parse_interfaces(if_name: dict[str, Any], if_descr: dict[str, Any], if_oper: dict[str, Any]) -> tuple[dict[int, str], dict[int, int]]:
    names: dict[int, str] = {}
    # Prefer ifName; fall back to ifDescr
    for key, val in if_descr.items():
        idx = _table_ifindex(key, OID_IF_DESCR)
        if idx is not None:
            names[idx] = _as_text(val) or f"ifIndex-{idx}"
    for key, val in if_name.items():
        idx = _table_ifindex(key, OID_IF_NAME)
        if idx is not None:
            text = _as_text(val)
            if text:
                names[idx] = text
    oper: dict[int, int] = {}
    for key, val in if_oper.items():
        idx = _table_ifindex(key, OID_IF_OPER)
        if idx is not None:
            code = expand_int_enum(val)
            if code is not None:
                oper[idx] = code
    return names, oper


def parse_cdp_neighbors(
    walks: dict[str, dict[str, Any]],
    interfaces: dict[int, str],
) -> list[Neighbor]:
    """Build Neighbor rows from cdpCacheTable column walks."""
    device_ids = table_by_index(walks.get("device_id", {}), OID_CDP_DEVICE_ID)
    indexes = sorted(device_ids.keys(), key=lambda s: [int(p) if p.isdigit() else p for p in s.split(".")])
    neighbors: list[Neighbor] = []
    addr_types = table_by_index(walks.get("addr_type", {}), OID_CDP_ADDR_TYPE)
    addrs = table_by_index(walks.get("address", {}), OID_CDP_ADDRESS)
    ports = table_by_index(walks.get("device_port", {}), OID_CDP_DEVICE_PORT)
    platforms = table_by_index(walks.get("platform", {}), OID_CDP_PLATFORM)

    for idx in indexes:
        parts = idx.split(".")
        if len(parts) < 2:
            continue
        ifindex = expand_int_enum(parts[0])
        remote_id = _as_text(device_ids.get(idx, ""))
        if not remote_id:
            continue
        local_port = interfaces.get(ifindex or -1, f"ifIndex-{ifindex}")
        neighbors.append(
            Neighbor(
                protocol="CDP",
                local_ifindex=ifindex,
                local_port=local_port,
                remote_id=remote_id,
                remote_port=_as_text(ports.get(idx, "")),
                remote_address=decode_cdp_address(addrs.get(idx, ""), addr_types.get(idx, 1)),
                remote_platform=_as_text(platforms.get(idx, "")),
            )
        )
    return neighbors


def parse_lldp_neighbors(
    rem_walks: dict[str, dict[str, Any]],
    loc_port_id: dict[str, Any],
    loc_port_desc: dict[str, Any],
    interfaces: dict[int, str],
) -> list[Neighbor]:
    """Build Neighbor rows from lldpRemTable, mapping local port via lldpLocPortTable or ifIndex."""
    sys_names = table_by_index(rem_walks.get("sys_name", {}), OID_LLDP_REM_SYS_NAME)
    chassis_ids = table_by_index(rem_walks.get("chassis_id", {}), OID_LLDP_REM_CHASSIS_ID)
    port_ids = table_by_index(rem_walks.get("port_id", {}), OID_LLDP_REM_PORT_ID)
    port_descs = table_by_index(rem_walks.get("port_desc", {}), OID_LLDP_REM_PORT_DESC)
    sys_descs = table_by_index(rem_walks.get("sys_desc", {}), OID_LLDP_REM_SYS_DESC)

    loc_ids = {normalize_oid(k) if not k[0].isdigit() else k: v for k, v in table_by_index(loc_port_id, OID_LLDP_LOC_PORT_ID).items()}
    loc_descs = {normalize_oid(k) if not k[0].isdigit() else k: v for k, v in table_by_index(loc_port_desc, OID_LLDP_LOC_PORT_DESC).items()}
    # Also accept already-suffixed maps
    if not loc_ids:
        loc_ids = {oid_suffix(k, OID_LLDP_LOC_PORT_ID) or k: v for k, v in loc_port_id.items()}
    if not loc_descs:
        loc_descs = {oid_suffix(k, OID_LLDP_LOC_PORT_DESC) or k: v for k, v in loc_port_desc.items()}

    keys = set(sys_names) | set(chassis_ids) | set(port_ids)
    neighbors: list[Neighbor] = []
    for idx in sorted(keys):
        parts = idx.split(".")
        if len(parts) < 3:
            continue
        local_port_num = expand_int_enum(parts[1])
        remote_id = _as_text(sys_names.get(idx, "")) or _as_text(chassis_ids.get(idx, ""))
        if not remote_id:
            continue
        local_port = _local_lldp_port(str(local_port_num), loc_ids, loc_descs, interfaces)
        remote_port = _as_text(port_descs.get(idx, "")) or _as_text(port_ids.get(idx, ""))
        neighbors.append(
            Neighbor(
                protocol="LLDP",
                local_ifindex=local_port_num,
                local_port=local_port,
                remote_id=remote_id,
                remote_port=remote_port,
                remote_address="",
                remote_platform=_as_text(sys_descs.get(idx, "")),
                remote_chassis_id=chassis_ids.get(idx, ""),
                remote_port_id=port_ids.get(idx, ""),
            )
        )
    return neighbors


def _local_lldp_port(
    port_num: str,
    loc_ids: dict[str, Any],
    loc_descs: dict[str, Any],
    interfaces: dict[int, str],
) -> str:
    for table in (loc_descs, loc_ids):
        val = _as_text(table.get(port_num, ""))
        if val:
            return val
    idx = expand_int_enum(port_num)
    if idx in interfaces:
        return interfaces[idx]
    return f"port-{port_num}"


# ---------------------------------------------------------------------------
# Poll a seed device
# ---------------------------------------------------------------------------

def poll_device(backend: SnmpBackend, device: SeedDevice, walk_lldp: bool = True) -> DeviceSnapshot:
    snap = DeviceSnapshot(seed_name=device.name, host=device.host, reachable=False)
    try:
        gets = backend.get(device.host, device.creds, [OID_SYS_NAME, OID_SYS_DESCR, OID_CDP_GLOBAL_DEVICE_ID])
    except SnmpError as exc:
        snap.error = str(exc)
        return snap

    snap.reachable = True
    snap.sys_name = _as_text(gets.get(OID_SYS_NAME, "")) or device.name
    snap.sys_descr = _as_text(gets.get(OID_SYS_DESCR, ""))
    snap.cdp_device_id = _as_text(gets.get(OID_CDP_GLOBAL_DEVICE_ID, ""))

    try:
        if_name = backend.walk(device.host, device.creds, OID_IF_NAME)
    except SnmpError:
        if_name = {}
    try:
        if_descr = backend.walk(device.host, device.creds, OID_IF_DESCR)
    except SnmpError:
        if_descr = {}
    try:
        if_oper = backend.walk(device.host, device.creds, OID_IF_OPER)
    except SnmpError as exc:
        if_oper = {}
        log.warning("ifOperStatus walk failed on %s: %s", device.host, exc)

    snap.interfaces, snap.oper_status = parse_interfaces(if_name, if_descr, if_oper)
    # ifAdminStatus tells intentionally shut ports (admin down) apart from
    # ports that are enabled but down, which is what "Warning" means.
    try:
        if_admin = backend.walk(device.host, device.creds, OID_IF_ADMIN)
    except SnmpError:
        if_admin = {}
    snap.admin_status = {}
    for key, val in if_admin.items():
        idx = _table_ifindex(key, OID_IF_ADMIN)
        code = expand_int_enum(val)
        if idx is not None and code is not None:
            snap.admin_status[idx] = code

    cdp_walks: dict[str, dict[str, Any]] = {}
    try:
        cdp_walks["device_id"] = backend.walk(device.host, device.creds, OID_CDP_DEVICE_ID)
        cdp_walks["device_port"] = backend.walk(device.host, device.creds, OID_CDP_DEVICE_PORT)
        try:
            cdp_walks["address"] = backend.walk(device.host, device.creds, OID_CDP_ADDRESS)
            cdp_walks["addr_type"] = backend.walk(device.host, device.creds, OID_CDP_ADDR_TYPE)
        except SnmpError:
            cdp_walks.setdefault("address", {})
            cdp_walks.setdefault("addr_type", {})
        try:
            cdp_walks["platform"] = backend.walk(device.host, device.creds, OID_CDP_PLATFORM)
        except SnmpError:
            cdp_walks["platform"] = {}
        snap.neighbors.extend(parse_cdp_neighbors(cdp_walks, snap.interfaces))
    except SnmpError as exc:
        log.info("No CDP table on %s (%s)", device.host, exc)

    if walk_lldp:
        try:
            rem: dict[str, dict[str, Any]] = {
                "sys_name": backend.walk(device.host, device.creds, OID_LLDP_REM_SYS_NAME),
                "chassis_id": {},
                "port_id": {},
                "port_desc": {},
                "sys_desc": {},
            }
            if rem["sys_name"] or True:
                for key, oid in (
                    ("chassis_id", OID_LLDP_REM_CHASSIS_ID),
                    ("port_id", OID_LLDP_REM_PORT_ID),
                    ("port_desc", OID_LLDP_REM_PORT_DESC),
                    ("sys_desc", OID_LLDP_REM_SYS_DESC),
                ):
                    try:
                        rem[key] = backend.walk(device.host, device.creds, oid)
                    except SnmpError:
                        rem[key] = {}
            try:
                loc_id = backend.walk(device.host, device.creds, OID_LLDP_LOC_PORT_ID)
            except SnmpError:
                loc_id = {}
            try:
                loc_desc = backend.walk(device.host, device.creds, OID_LLDP_LOC_PORT_DESC)
            except SnmpError:
                loc_desc = {}
            snap.neighbors.extend(parse_lldp_neighbors(rem, loc_id, loc_desc, snap.interfaces))
        except SnmpError as exc:
            log.info("No LLDP table on %s (%s)", device.host, exc)

    return snap


def ping_host(host: str, timeout: float = 1.0) -> bool:
    try:
        proc = subprocess.run(
            ["ping", "-c", "1", "-W", str(max(1, int(timeout))), host],
            capture_output=True,
            timeout=timeout + 2,
        )
        return proc.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Topology -> Node Graph JSON
# ---------------------------------------------------------------------------

def _aliases_for(snap: DeviceSnapshot) -> set[str]:
    aliases = {
        normalize_device_id(snap.seed_name),
        normalize_device_id(snap.sys_name),
        normalize_device_id(snap.cdp_device_id),
        normalize_device_id(snap.host),
    }
    return {a for a in aliases if a}


def normalize_mac(value: Any) -> str:
    """Return a MAC as 12 lowercase hex digits, or "" if the value is not a MAC.

    Accepts bare (021122334455), colon (02:11:22:33:44:55), dash (02-11-22-33-44-55),
    dotted (0211.2233.4455), spaced hex dumps ("02 11 22 33 44 55", net-snmp Hex-STRING),
    and raw 6-octet values (bytes).
    """
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex() if len(value) == 6 else ""
    if isinstance(value, (list, tuple)) and len(value) == 6 and all(isinstance(b, int) for b in value):
        try:
            return bytes(value).hex()
        except ValueError:
            return ""
    text = str(value).strip().strip('"')
    if not text:
        return ""
    if re.fullmatch(r"[0-9A-Fa-f]{12}", text):
        return text.lower()
    if re.fullmatch(r"(?:[0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}", text):
        return re.sub(r"[:\-]", "", text).lower()
    if re.fullmatch(r"[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}\.[0-9A-Fa-f]{4}", text):
        return text.replace(".", "").lower()
    if re.fullmatch(r"(?:[0-9A-Fa-f]{2} ){5}[0-9A-Fa-f]{2}", text):
        return text.replace(" ", "").lower()
    return ""


def _platform_tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) >= 3}


def platforms_match(a: str, b: str) -> bool:
    """Loose platform/description match: one starts with the other (LLDP sysDescr is often
    truncated), or they share a model-like token (letters + digits, e.g. ap3000)."""
    a_n = re.sub(r"\s+", " ", (a or "").strip().lower()).rstrip(". ")
    b_n = re.sub(r"\s+", " ", (b or "").strip().lower()).rstrip(". ")
    if not a_n or not b_n:
        return False
    if a_n.startswith(b_n) or b_n.startswith(a_n):
        return True
    shared = _platform_tokens(a_n) & _platform_tokens(b_n)
    return any(re.search(r"[a-z]", w) and re.search(r"\d", w) for w in shared)


def reconcile_cdp_lldp(snap: DeviceSnapshot) -> None:
    """Give CDP and LLDP sightings of the same neighbour one remote_id (in place).

    1. MAC match: a CDP remote_id that is a MAC equals an LLDP neighbour's chassis ID
       (or its port ID, when that is a MAC). The friendly LLDP sysName becomes the name;
       the CDP IP and platform are kept.
    2. Fallback, only when the LLDP chassis ID is missing or not a MAC: same local port
       (normalized) and matching platform/description, and exactly one candidate.
    Different chassis MACs are never merged, even on the same port and model.
    """
    cdp = [n for n in snap.neighbors if n.protocol == "CDP"]
    lldp = [n for n in snap.neighbors if n.protocol == "LLDP"]
    if not cdp or not lldp:
        return

    def lldp_macs(n: Neighbor) -> set[str]:
        return {m for m in (normalize_mac(n.remote_chassis_id), normalize_mac(n.remote_port_id)) if m}

    merged_lldp: set[int] = set()
    merged_cdp: set[int] = set()
    pairs: list[tuple[Neighbor, list[Neighbor]]] = []

    for c in cdp:
        mac = normalize_mac(c.remote_id)
        if not mac:
            continue
        hits = [l for l in lldp if mac in lldp_macs(l)]
        if hits:
            pairs.append((c, hits))
            merged_cdp.add(id(c))
            merged_lldp.update(id(l) for l in hits)

    for c in cdp:
        if id(c) in merged_cdp:
            continue
        port = port_match_key(c.local_port)
        cands = [
            l for l in lldp
            if id(l) not in merged_lldp
            and not normalize_mac(l.remote_chassis_id)
            and port_match_key(l.local_port) == port
            and platforms_match(c.remote_platform, l.remote_platform)
        ]
        # Only merge when exactly one LLDP candidate matches and no other CDP
        # neighbour on that port could claim it.
        rivals = [
            o for o in cdp
            if id(o) not in merged_cdp and port_match_key(o.local_port) == port
            and any(platforms_match(o.remote_platform, l.remote_platform) for l in cands)
        ]
        if len(cands) == 1 and len(rivals) == 1:
            pairs.append((c, cands))
            merged_cdp.add(id(c))
            merged_lldp.add(id(cands[0]))

    for c, hits in pairs:
        name = ""
        for l in hits:
            if l.remote_id and not normalize_mac(l.remote_id):
                name = l.remote_id
                break
        name = name or hits[0].remote_id or c.remote_id
        c.remote_id = name
        for l in hits:
            l.remote_id = name
            if c.remote_address and not l.remote_address:
                l.remote_address = c.remote_address
            if c.remote_platform:
                l.remote_platform = c.remote_platform
            # Same device on the same local port: use one remote port label so the
            # CDP and LLDP sightings collapse into a single edge.
            if port_match_key(l.local_port) == port_match_key(c.local_port):
                l.remote_port = c.remote_port or l.remote_port
                # fa1 vs fastethernet1: use one local port label so the edge key matches.
                l.local_port = c.local_port or l.local_port


def reconcile_all(snapshots: list[DeviceSnapshot]) -> None:
    for snap in snapshots:
        reconcile_cdp_lldp(snap)


# ---------------------------------------------------------------------------
# Last-known topology cache (survive outages and poller restarts)
# ---------------------------------------------------------------------------

CACHE_FILENAME = "topology_cache.json"
CACHE_VERSION = 1


def _cache_ttl_seconds(configured: Any = None) -> float:
    raw = configured if configured is not None else os.environ.get("TOPOLOGY_CACHE_TTL")
    if raw is None or raw == "":
        return 0.0
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def neighbor_cache_key(neigh: Neighbor) -> tuple[str, str, str, str]:
    return (
        neigh.protocol,
        normalize_device_id(neigh.remote_id),
        port_match_key(neigh.local_port),
        port_match_key(neigh.remote_port),
    )


def _json_safe_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, (list, tuple)) and value and all(isinstance(x, int) for x in value):
        try:
            return bytes(value).hex()
        except ValueError:
            return list(value)
    return value


def neighbor_to_dict(neigh: Neighbor) -> dict[str, Any]:
    return {
        "protocol": neigh.protocol,
        "local_ifindex": neigh.local_ifindex,
        "local_port": neigh.local_port,
        "remote_id": neigh.remote_id,
        "remote_port": neigh.remote_port,
        "remote_address": neigh.remote_address,
        "remote_platform": neigh.remote_platform,
        "remote_chassis_id": _json_safe_value(neigh.remote_chassis_id),
        "remote_port_id": _json_safe_value(neigh.remote_port_id),
    }


def neighbor_from_dict(data: dict[str, Any]) -> Neighbor:
    ifindex = data.get("local_ifindex")
    try:
        ifindex_i = int(ifindex) if ifindex is not None and ifindex != "" else None
    except (TypeError, ValueError):
        ifindex_i = None
    return Neighbor(
        protocol=str(data.get("protocol") or "CDP"),
        local_ifindex=ifindex_i,
        local_port=str(data.get("local_port") or ""),
        remote_id=str(data.get("remote_id") or ""),
        remote_port=str(data.get("remote_port") or ""),
        remote_address=str(data.get("remote_address") or ""),
        remote_platform=str(data.get("remote_platform") or ""),
        remote_chassis_id=data.get("remote_chassis_id") or "",
        remote_port_id=data.get("remote_port_id") or "",
        cached=True,
    )


def _int_keyed(mapping: Any) -> dict[int, Any]:
    out: dict[int, Any] = {}
    if not isinstance(mapping, dict):
        return out
    for key, val in mapping.items():
        try:
            out[int(key)] = val
        except (TypeError, ValueError):
            continue
    return out


def clone_snapshot(snap: DeviceSnapshot) -> DeviceSnapshot:
    return DeviceSnapshot(
        seed_name=snap.seed_name,
        host=snap.host,
        reachable=snap.reachable,
        sys_name=snap.sys_name,
        sys_descr=snap.sys_descr,
        cdp_device_id=snap.cdp_device_id,
        interfaces=dict(snap.interfaces),
        oper_status=dict(snap.oper_status),
        admin_status=dict(snap.admin_status),
        neighbors=[replace(n) for n in snap.neighbors],
        error=snap.error,
    )


def snapshot_to_cache_entry(snap: DeviceSnapshot, last_seen: float) -> dict[str, Any]:
    return {
        "seed_name": snap.seed_name,
        "host": snap.host,
        "sys_name": snap.sys_name,
        "sys_descr": snap.sys_descr,
        "cdp_device_id": snap.cdp_device_id,
        "interfaces": {str(k): v for k, v in snap.interfaces.items()},
        "oper_status": {str(k): v for k, v in snap.oper_status.items()},
        "admin_status": {str(k): v for k, v in snap.admin_status.items()},
        "neighbors": [neighbor_to_dict(n) for n in snap.neighbors],
        "last_seen": last_seen,
    }


def cache_entry_aliases(entry: dict[str, Any]) -> set[str]:
    aliases = {
        normalize_device_id(str(entry.get("seed_name") or "")),
        normalize_device_id(str(entry.get("sys_name") or "")),
        normalize_device_id(str(entry.get("cdp_device_id") or "")),
        normalize_device_id(str(entry.get("host") or "")),
    }
    return {a for a in aliases if a}


def local_neighbor_port_down(snap: DeviceSnapshot, neigh: Neighbor) -> bool:
    """True when the live snapshot shows the local port facing this neighbour as not up."""
    if neigh.local_ifindex is not None and neigh.local_ifindex in snap.oper_status:
        return not is_oper_up(snap.oper_status[neigh.local_ifindex])
    want = port_match_key(neigh.local_port)
    if not want:
        return False
    for idx, name in snap.interfaces.items():
        if port_match_key(name) == want:
            oper = snap.oper_status.get(idx)
            if oper is not None:
                return not is_oper_up(oper)
    return False


class TopologyCache:
    """Last-known per-seed SNMP/CDP/LLDP snapshot, persisted under OUTPUT_DIR."""

    def __init__(self) -> None:
        self.devices: dict[str, dict[str, Any]] = {}
        self.updated: str = ""

    def clear(self) -> None:
        self.devices = {}
        self.updated = ""

    def get(self, seed_name: str, host: str = "") -> dict[str, Any] | None:
        if seed_name and seed_name in self.devices:
            return self.devices[seed_name]
        if host:
            for entry in self.devices.values():
                if str(entry.get("host") or "") == host:
                    return entry
        return None

    def prune(self, active_seeds: Iterable[str], ttl_seconds: float = 0, now: float | None = None) -> None:
        active = {str(name) for name in active_seeds if name}
        now = time.time() if now is None else now
        kept: dict[str, dict[str, Any]] = {}
        for key, entry in self.devices.items():
            seed = str(entry.get("seed_name") or key)
            if seed not in active and key not in active:
                continue
            if ttl_seconds and ttl_seconds > 0:
                try:
                    last_seen = float(entry.get("last_seen") or 0)
                except (TypeError, ValueError):
                    last_seen = 0
                if last_seen and (now - last_seen) > ttl_seconds:
                    continue
            kept[key] = entry
        self.devices = kept

    def update_from_snapshots(self, snapshots: list[DeviceSnapshot], now: float | None = None) -> None:
        now = time.time() if now is None else now
        for snap in snapshots:
            key = snap.seed_name or snap.host
            if not key:
                continue
            if snap.reachable:
                stored = clone_snapshot(snap)
                for neigh in stored.neighbors:
                    neigh.cached = False
                self.devices[key] = snapshot_to_cache_entry(stored, now)
        self.updated = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))

    def to_dict(self) -> dict[str, Any]:
        return {"version": CACHE_VERSION, "updated": self.updated, "devices": self.devices}

    @classmethod
    def from_dict(cls, data: Any) -> "TopologyCache":
        cache = cls()
        if not isinstance(data, dict):
            return cache
        devices = data.get("devices")
        if isinstance(devices, dict):
            cache.devices = {str(k): v for k, v in devices.items() if isinstance(v, dict)}
        cache.updated = str(data.get("updated") or "")
        return cache

    def save(self, output_dir: Path) -> Path:
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / CACHE_FILENAME
        _atomic_write(path, self.to_dict())
        return path

    @classmethod
    def load(cls, output_dir: Path) -> "TopologyCache":
        path = Path(output_dir) / CACHE_FILENAME
        if not path.is_file():
            return cls()
        try:
            return cls.from_dict(json.loads(path.read_text()))
        except Exception as exc:
            log.warning("Could not read topology cache %s: %s", path, exc)
            return cls()


def apply_topology_cache(
    snapshots: list[DeviceSnapshot],
    cache: TopologyCache,
    ttl_seconds: float = 0,
    now: float | None = None,
) -> list[DeviceSnapshot]:
    """Fill unreachable devices and dropped down-neighbours from the last-known cache.

    Live CDP/LLDP tables win when both ends are reachable. Cached neighbours are
    kept when the local device is unreachable, the remote seed is unreachable, or
    the local port facing that neighbour is down.
    """
    now = time.time() if now is None else now
    merged = [clone_snapshot(s) for s in snapshots]

    down_aliases: set[str] = set()
    for snap in merged:
        if snap.reachable:
            continue
        down_aliases |= _aliases_for(snap)
        entry = cache.get(snap.seed_name, snap.host)
        if entry:
            down_aliases |= cache_entry_aliases(entry)

    def remote_is_down(remote_id: str) -> bool:
        key = normalize_device_id(remote_id)
        return bool(key) and key in down_aliases

    def entry_usable(entry: dict[str, Any] | None) -> dict[str, Any] | None:
        if not entry:
            return None
        if ttl_seconds and ttl_seconds > 0:
            try:
                last_seen = float(entry.get("last_seen") or 0)
            except (TypeError, ValueError):
                last_seen = 0
            if last_seen and (now - last_seen) > ttl_seconds:
                return None
        return entry

    for snap in merged:
        entry = entry_usable(cache.get(snap.seed_name, snap.host))
        if not entry:
            continue
        cached_neighbors = [neighbor_from_dict(n) for n in (entry.get("neighbors") or []) if isinstance(n, dict)]
        if not snap.reachable:
            snap.sys_name = snap.sys_name or str(entry.get("sys_name") or "")
            snap.sys_descr = snap.sys_descr or str(entry.get("sys_descr") or "")
            snap.cdp_device_id = snap.cdp_device_id or str(entry.get("cdp_device_id") or "")
            if not snap.interfaces:
                snap.interfaces = {k: str(v) for k, v in _int_keyed(entry.get("interfaces")).items()}
            if not snap.oper_status:
                snap.oper_status = {k: int(v) for k, v in _int_keyed(entry.get("oper_status")).items() if str(v).isdigit() or isinstance(v, int)}
            if not snap.admin_status:
                snap.admin_status = {k: int(v) for k, v in _int_keyed(entry.get("admin_status")).items() if str(v).isdigit() or isinstance(v, int)}
            if not snap.neighbors:
                snap.neighbors = cached_neighbors
            else:
                have = {neighbor_cache_key(n) for n in snap.neighbors}
                for neigh in cached_neighbors:
                    if neighbor_cache_key(neigh) not in have:
                        snap.neighbors.append(neigh)
            continue

        live_keys = {neighbor_cache_key(n) for n in snap.neighbors}
        for neigh in cached_neighbors:
            if neighbor_cache_key(neigh) in live_keys:
                continue
            if remote_is_down(neigh.remote_id) or local_neighbor_port_down(snap, neigh):
                snap.neighbors.append(neigh)
                live_keys.add(neighbor_cache_key(neigh))
    return merged


def cache_path(output_dir: Path | str) -> Path:
    return Path(output_dir) / CACHE_FILENAME


def clear_topology_cache(output_dir: Path | str) -> None:
    path = cache_path(output_dir)
    try:
        path.unlink(missing_ok=True)
    except TypeError:  # pragma: no cover - Python < 3.8
        if path.exists():
            path.unlink()
    except OSError as exc:
        log.warning("Could not clear topology cache %s: %s", path, exc)


# ---------------------------------------------------------------------------
# Tier / role inference for layout (Layered Core -> Dist -> Access -> AP)
# ---------------------------------------------------------------------------

TIER_CORE, TIER_DIST, TIER_ACCESS, TIER_AP = 0, 1, 2, 3

# (rank, role label, regex). Checked in this order, so "core" beats "switch"
# in names like core-sw-01, and "access" beats the generic "switch".
_TIER_RULES: list[tuple[int, str, "re.Pattern[str]"]] = [
    (TIER_CORE, "Core", re.compile(r"core|head[\s_-]?end|spine", re.I)),
    (TIER_DIST, "Router", re.compile(r"router|edgerouter|rtr", re.I)),
    (TIER_DIST, "Dist", re.compile(r"dist|aggregat|(?:^|[^a-z])agg(?:[^a-z]|$)", re.I)),
    (TIER_AP, "AP", re.compile(r"access[\s_-]?point|ap(?:[^a-z]|\d|$)|wifi|wi-fi|wireless|(?:^|[^a-z])mr\d", re.I)),
    (TIER_ACCESS, "Access", re.compile(r"access|(?:^|[^a-z])acc(?:[^a-z]|\d|$)", re.I)),
    (TIER_ACCESS, "Switch", re.compile(r"switch|(?:^|[^a-z])sw(?:[^a-z]|\d|$)", re.I)),
]

TIER_RADIUS = {TIER_CORE: 42, TIER_DIST: 36, TIER_ACCESS: 32, TIER_AP: 28}
RADIUS_UNMANAGED = 28


def infer_tier(*texts: str) -> tuple[int, str]:
    """Return (tier rank, role label) from the first text that names a tier.

    Pass name candidates in priority order (sysName, seed name, platform,
    sysDescr). Unknown devices fall back to the Access tier (rank 2, "Switch").
    """
    for text in texts:
        if not text:
            continue
        t = str(text)
        for rank, role, pattern in _TIER_RULES:
            if pattern.search(t):
                return rank, role
    return TIER_ACCESS, "Switch"


def build_topology(
    snapshots: list[DeviceSnapshot],
    probe_unmanaged: bool = False,
    default_creds: SnmpCreds | None = None,
    backend: SnmpBackend | None = None,
    probe_ping: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Turn device snapshots into Node Graph nodes and edges.

    Node color: green = seed up, yellow = seed Warning, red = seed down,
    gray = unmanaged neighbor. Grafana 12.4 draws `color` as the node ring.
    Down nodes are `highlighted` (Grafana fills those circles #a00 red).
    Warning nodes stay unhighlighted so the fill stays dark and the ring is yellow.
    Edges are deduped bidirectionally. mainstat is local/remote ports;
    color follows operational status of the known side(s).
    """
    reconcile_all(snapshots)

    # Choose a stable node id: prefer sysName, then configured name, then host
    def node_id_for(snap: DeviceSnapshot) -> str:
        return snap.sys_name or snap.seed_name or snap.host

    alias_to_id: dict[str, str] = {}
    nodes_by_id: dict[str, dict[str, Any]] = {}
    snap_by_node: dict[str, DeviceSnapshot] = {}

    for snap in snapshots:
        nid = node_id_for(snap)
        if snap.reachable:
            color, status, role = COLOR_UP, "Up", "seed"
        else:
            color, status, role = COLOR_DOWN, "Down", "seed"
        _rank, tier_role = infer_tier(snap.sys_name, snap.seed_name, snap.sys_descr)
        subtitle = snap.host if snap.host != nid else (snap.sys_descr[:40] if snap.sys_descr else "seed")
        seed_details: dict[str, Any] = {
            # Kept for kentik_label_sync.py (seed vs unmanaged).
            "role": role,
            "platform": snap.sys_descr[:80] if snap.sys_descr else "",
            "neighbors": len({normalize_device_id(n.remote_id) for n in snap.neighbors if n.remote_id} - _aliases_for(snap)) or "",
        }
        # Only show IP / names in the hover card when they are not already shown.
        if snap.host and snap.host != subtitle:
            seed_details["ip"] = snap.host
        if snap.seed_name and snap.seed_name != nid:
            seed_details["seedName"] = snap.seed_name
        if snap.error:
            seed_details["error"] = snap.error
        node = make_node(
            nid,
            title=nid,
            subtitle=subtitle,
            mainstat=status,
            secondarystat=tier_role,
            color=color,
            details=seed_details,
        )
        node["nodeRadius"] = TIER_RADIUS.get(_rank, 32)
        node["highlighted"] = not snap.reachable
        node["_tier"] = _rank
        nodes_by_id[nid] = node
        snap_by_node[nid] = snap
        for alias in _aliases_for(snap):
            alias_to_id[alias] = nid

    # Collect unique unmanaged neighbors (and optionally probe them)
    unmanaged: dict[str, dict[str, str]] = {}
    for snap in snapshots:
        for neigh in snap.neighbors:
            key = normalize_device_id(neigh.remote_id)
            if not key:
                continue
            if key in alias_to_id:
                continue
            entry = unmanaged.setdefault(
                key,
                {
                    "title": neigh.remote_id,
                    "ip": neigh.remote_address,
                    "platform": neigh.remote_platform,
                },
            )
            if neigh.remote_address and not entry.get("ip"):
                entry["ip"] = neigh.remote_address
            if neigh.remote_platform and not entry.get("platform"):
                entry["platform"] = neigh.remote_platform

    if probe_unmanaged and (backend is not None or probe_ping):
        for key, entry in unmanaged.items():
            target = entry.get("ip") or ""
            if not target:
                continue
            snmp_ok = False
            if backend is not None and default_creds is not None:
                try:
                    got = backend.get(target, default_creds, [OID_SYS_NAME])
                    name = _as_text(got.get(OID_SYS_NAME, ""))
                    if name:
                        entry["title"] = name
                        entry["sysName"] = name
                    snmp_ok = True
                except SnmpError:
                    snmp_ok = False
            ping_ok = ping_host(target) if probe_ping else False
            entry["probe"] = "snmp" if snmp_ok else ("ping" if ping_ok else "none")

    for key, entry in unmanaged.items():
        nid = entry["title"]
        # Avoid colliding with a seed id
        if nid in nodes_by_id:
            nid = f"{nid} (unmanaged)"
        u_sub = entry.get("ip") or entry.get("platform") or "unmanaged neighbor"
        u_details: dict[str, Any] = {
            "role": "unmanaged",
            "platform": entry.get("platform", ""),
            "probe": entry.get("probe", ""),
        }
        # kentik_label_sync.py matches by IP; keep it only if the subtitle is not the IP.
        if entry.get("ip") and entry.get("ip") != u_sub:
            u_details["ip"] = entry.get("ip", "")
        unode = make_node(
            nid,
            title=entry["title"],
            subtitle=u_sub,
            mainstat="Unmanaged",
            secondarystat="Neighbor",
            color=COLOR_UNMANAGED,
            details=u_details,
        )
        unode["nodeRadius"] = RADIUS_UNMANAGED
        unode["highlighted"] = False
        unode["_tier"] = infer_tier(entry["title"], entry.get("platform", ""))[0]
        nodes_by_id[nid] = unode
        alias_to_id[key] = nid
        alias_to_id[normalize_device_id(entry["title"])] = nid

    def resolve(remote_id: str) -> str | None:
        return alias_to_id.get(normalize_device_id(remote_id))

    # Build edges, dedupe CDP+LLDP and both directions
    edges_acc: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for snap in snapshots:
        src = node_id_for(snap)
        for neigh in snap.neighbors:
            dst = resolve(neigh.remote_id)
            if not dst or dst == src:
                continue
            local_oper = None
            if neigh.local_ifindex is not None:
                local_oper = snap.oper_status.get(neigh.local_ifindex)
            key = edge_pair_key(src, neigh.local_port, dst, neigh.remote_port)
            # Map this sighting's ports onto the ordered key
            if (src, normalize_port(neigh.local_port) or neigh.local_port) == (key[0], key[1]):
                label_a, label_b = neigh.local_port, neigh.remote_port
            else:
                label_a, label_b = neigh.remote_port, neigh.local_port
            existing = edges_acc.get(key)
            protocols = {neigh.protocol}
            opers = [local_oper] if local_oper is not None else []
            cached_only = bool(neigh.cached)
            if existing:
                protocols |= set(existing["_protocols"])
                opers = existing["_opers"] + opers
                label_a = prefer_port_label(existing["local_port"], label_a)
                label_b = prefer_port_label(existing["remote_port"], label_b)
                cached_only = bool(existing.get("_cached")) and cached_only
            up = all(is_oper_up(o) for o in opers) if opers else True
            main = f"{label_a} ↔ {label_b}"
            edges_acc[key] = {
                "_protocols": sorted(protocols),
                "_opers": opers,
                "_cached": cached_only,
                "src": key[0],
                "dst": key[2],
                "local_port": label_a,
                "remote_port": label_b,
                "up": up,
                "main": main,
            }

    def tier_of(nid: str) -> int:
        node = nodes_by_id.get(nid)
        if node is not None and "_tier" in node:
            return int(node["_tier"])
        return infer_tier(nid)[0]

    unreachable_ids = {nid for nid, snap in snap_by_node.items() if not snap.reachable}

    edges: list[dict[str, Any]] = []
    for key, rec in edges_acc.items():
        eid = f"{key[0]}|{normalize_port(key[1])}|{key[2]}|{normalize_port(key[3])}"
        src, dst = rec["src"], rec["dst"]
        endpoint_down = src in unreachable_ids or dst in unreachable_ids
        cached = bool(rec.get("_cached"))
        up = bool(rec["up"]) and not endpoint_down and not cached
        status = "Up" if up else "Down"
        port_src, port_dst = rec["local_port"], rec["remote_port"]
        # Orient upstream -> downstream (core -> dist -> access -> AP) so the
        # Grafana Layered layout puts tiers in left-to-right columns. Same-tier
        # links (and equal names) keep alphabetical order.
        if (tier_of(dst), dst.lower()) < (tier_of(src), src.lower()):
            src, dst = dst, src
            port_src, port_dst = port_dst, port_src
        details = {"protocol": ",".join(rec["_protocols"])}
        if cached:
            details["cached"] = "true"
        edge = make_edge(
            eid,
            source=src,
            target=dst,
            mainstat=f"{port_src} ↔ {port_dst}",
            secondarystat=status,
            color=COLOR_UP if up else COLOR_DOWN,
            details=details,
        )
        edge["highlighted"] = not up
        edges.append(edge)
    edges.sort(key=lambda e: (tier_of(e["source"]), e["source"].lower(), e["target"].lower(), e["id"]))

    apply_warning_state(nodes_by_id, edges, snap_by_node)

    for node in nodes_by_id.values():
        node.pop("_tier", None)

    meta = {
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "seed_devices": len(snapshots),
        "reachable": sum(1 for s in snapshots if s.reachable),
        "nodes": len(nodes_by_id),
        "edges": len(edges),
    }
    return list(nodes_by_id.values()), edges, meta


def degraded_interfaces(snap: DeviceSnapshot) -> list[str]:
    """Names of interfaces that are administratively enabled but not operationally up.

    Ports that are shut on purpose (ifAdminStatus != 1) are ignored, so unused
    ports do not put a healthy device into Warning. ifOperStatus notPresent(6)
    is ignored too. If the device has no ifAdminStatus data, every port that is
    not up counts.
    """
    out: list[str] = []
    linked = {n.local_ifindex for n in snap.neighbors if n.local_ifindex is not None}
    for idx, oper in sorted(snap.oper_status.items()):
        if oper in (1, 6):
            continue
        admin = snap.admin_status.get(idx)
        if admin is not None and admin != 1:
            continue
        name = snap.interfaces.get(idx) or f"ifIndex-{idx}"
        out.append(normalize_port(name) or name)
    return out


def apply_warning_state(
    nodes_by_id: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    snap_by_node: dict[str, DeviceSnapshot],
) -> None:
    """Mark reachable seed devices Yellow (Warning) when they have a port that
    is enabled but down, or a Down link. Unreachable devices stay Red (Down).

    Grafana 12.4 Node Graph uses `color` for the outer ring and fills
    `highlighted` nodes with #a00. Warning nodes keep highlighted=false so
    they show a yellow ring on the dark panel fill instead of a red center.
    """
    down_links: dict[str, int] = {}
    for e in edges:
        if e.get("secondarystat") == "Down":
            down_links[e["source"]] = down_links.get(e["source"], 0) + 1
            down_links[e["target"]] = down_links.get(e["target"], 0) + 1
    for nid, snap in snap_by_node.items():
        node = nodes_by_id.get(nid)
        if node is None or not snap.reachable:
            continue
        bad = degraded_interfaces(snap)
        links = down_links.get(nid, 0)
        if not bad and not links:
            continue
        reasons: list[str] = []
        if bad:
            shown = ", ".join(bad[:4]) + (f" +{len(bad) - 4} more" if len(bad) > 4 else "")
            reasons.append(f"{len(bad)} interface{'s' if len(bad) != 1 else ''} down: {shown}")
        if links:
            reasons.append(f"{links} link{'s' if links != 1 else ''} down")
        node["mainstat"] = node["mainStat"] = "Warning"
        node["color"] = COLOR_WARN
        # Do not highlight: Grafana 12.4 fills highlighted nodes with #a00 red.
        node["highlighted"] = False
        node["detail__warning"] = "; ".join(reasons)


def make_node(
    nid: str,
    title: str,
    subtitle: str,
    mainstat: str,
    secondarystat: str,
    color: str,
    details: dict[str, str],
) -> dict[str, Any]:
    """Node Graph node. Official Grafana fields are lowercase; Infinity docs use camelCase."""
    node: dict[str, Any] = {
        "id": nid,
        "title": title,
        "subtitle": subtitle or "",
        "subTitle": subtitle or "",
        "mainstat": mainstat,
        "mainStat": mainstat,
        "secondarystat": secondarystat or "",
        "secondaryStat": secondarystat or "",
        "color": color,
    }
    for k, v in details.items():
        if v:
            node[f"detail__{k}"] = v
    return node


def make_edge(
    eid: str,
    source: str,
    target: str,
    mainstat: str,
    secondarystat: str,
    color: str,
    details: dict[str, str],
) -> dict[str, Any]:
    edge: dict[str, Any] = {
        "id": eid,
        "source": source,
        "target": target,
        "mainstat": mainstat,
        "mainStat": mainstat,
        "secondarystat": secondarystat,
        "secondaryStat": secondarystat,
        "color": color,
        "thickness": 3 if secondarystat == "Up" else 2,
    }
    for k, v in details.items():
        if v:
            edge[f"detail__{k}"] = v
    return edge


def graph_payload(nodes: list[dict], edges: list[dict], meta: dict | None = None) -> dict[str, Any]:
    payload = {"nodes": nodes, "edges": edges}
    if meta:
        payload["meta"] = meta
    return payload


# ---------------------------------------------------------------------------
# Sample (generic, no customer data)
# ---------------------------------------------------------------------------

def sample_snapshots() -> list[DeviceSnapshot]:
    """Synthetic lab topology used for the bundled example JSON and preview PNG."""
    edge = DeviceSnapshot(
        seed_name="edge-fw-01",
        host="192.0.2.1",
        reachable=True,
        sys_name="edge-fw-01",
        sys_descr="Example edge firewall",
        cdp_device_id="edge-fw-01",
        interfaces={1: "Gi0/0", 2: "Gi0/1"},
        oper_status={1: 1, 2: 1},
        neighbors=[
            Neighbor("CDP", 2, "Gi0/1", "core-sw-01", "Gi1/0/1", "192.0.2.10", "Catalyst switch"),
            Neighbor("CDP", 1, "Gi0/0", "wan-peer-01", "Gi0/0", "192.0.2.254", "WAN CPE"),
        ],
    )
    core = DeviceSnapshot(
        seed_name="core-sw-01",
        host="192.0.2.10",
        reachable=True,
        sys_name="core-sw-01",
        sys_descr="Example core switch",
        cdp_device_id="core-sw-01",
        interfaces={1: "GigabitEthernet1/0/1", 2: "GigabitEthernet1/0/2", 3: "GigabitEthernet1/0/3", 24: "GigabitEthernet1/0/24"},
        oper_status={1: 1, 2: 1, 3: 2, 24: 1},
        neighbors=[
            Neighbor("CDP", 1, "GigabitEthernet1/0/1", "edge-fw-01", "GigabitEthernet0/1", "192.0.2.1", "Edge firewall"),
            Neighbor("CDP", 2, "GigabitEthernet1/0/2", "access-sw-01", "Gi1/0/24", "192.0.2.11", "Access switch"),
            Neighbor("CDP", 3, "GigabitEthernet1/0/3", "access-sw-02", "Gi1/0/24", "192.0.2.12", "Access switch"),
            Neighbor("LLDP", 24, "GigabitEthernet1/0/24", "core-sw-01", "Gi1/0/24", "", ""),  # ignored self
        ],
    )
    access1 = DeviceSnapshot(
        seed_name="access-sw-01",
        host="192.0.2.11",
        reachable=True,
        sys_name="access-sw-01",
        sys_descr="Example access switch",
        cdp_device_id="access-sw-01.lab.example",
        interfaces={24: "Gi1/0/24", 1: "Gi1/0/1", 2: "Gi1/0/2"},
        oper_status={24: 1, 1: 1, 2: 1},
        neighbors=[
            Neighbor("CDP", 24, "Gi1/0/24", "core-sw-01", "Gi1/0/2", "192.0.2.10", "Catalyst switch"),
            Neighbor("CDP", 1, "Gi1/0/1", "ap-floor1-01", "Port 0", "192.0.2.21", "Wireless AP"),
            Neighbor("CDP", 2, "Gi1/0/2", "ap-floor1-02", "Port 0", "192.0.2.22", "Wireless AP"),
        ],
    )
    access2 = DeviceSnapshot(
        seed_name="access-sw-02",
        host="192.0.2.12",
        reachable=False,
        sys_name="access-sw-02",
        sys_descr="Example access switch",
        error="SNMP timeout",
        interfaces={},
        oper_status={},
        neighbors=[],
    )
    return [edge, core, access1, access2]


# ---------------------------------------------------------------------------
# Optional Kentik NMS source (documented Query Data + Show API Call workflow)
# ---------------------------------------------------------------------------

# Query Data method of the V5 Query API (US / EU).
# The same KB article also shows https://api.kentik.com/api/next/v5/query/topXdata
# as the HTTP request URL. Override with KENTIK_QUERY_URL or defaults.kentik.query_url
# using the exact URL from Metrics Explorer → Actions → Show API Call → For Data.
KENTIK_QUERY_URLS = {
    "US": "https://api.kentik.com/api/v5/query/topXdata",
    "EU": "https://api.kentik.eu/api/v5/query/topXdata",
}

# Public NMS MetricsSchemaService (api-schema-public proto/kentik/nms/v202505):
# GET /nms/v202505/metrics_schema — schema catalog, not a data query.
KENTIK_SCHEMA_URLS = {
    "US": "https://grpc.api.kentik.com/nms/v202505/metrics_schema",
    "EU": "https://grpc.api.kentik.eu/nms/v202505/metrics_schema",
}


def kentik_auth_headers(email: str, token: str) -> dict[str, str]:
    """Documented V5/V6 auth headers (KB: Authentication & Base URLs)."""
    return {
        "X-CH-Auth-Email": email,
        "X-CH-Auth-API-Token": token,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def kentik_query_url(region: str, override: str | None = None) -> str:
    if override:
        return override
    key = (region or "US").strip().upper()
    if key in KENTIK_QUERY_URLS:
        return KENTIK_QUERY_URLS[key]
    # Custom region: require an explicit URL
    raise ValueError("Custom Kentik region requires defaults.kentik.query_url or KENTIK_QUERY_URL")


def kentik_schema_url(region: str, override: str | None = None) -> str:
    if override:
        return override
    key = (region or "US").strip().upper()
    if key in KENTIK_SCHEMA_URLS:
        return KENTIK_SCHEMA_URLS[key]
    raise ValueError("Custom Kentik region requires defaults.kentik.schema_url")


def kentik_http_json(method: str, url: str, headers: dict[str, str], body: Any | None = None, timeout: float = 60.0) -> Any:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Kentik HTTP {exc.code} on {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Kentik request failed for {url}: {exc}") from exc
    if not raw.strip():
        return {}
    return json.loads(raw)


def load_show_api_call_body(path: Path) -> dict[str, Any] | None:
    """Load a JSON body copied from Metrics Explorer Show API Call.

    Placeholder files (empty queries or comment-only) are skipped. The poller
    does not invent a Query API body.
    """
    if not path.is_file():
        return None
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path} must be a JSON object (the Show API Call body)")
    # Placeholder detections
    keys = {k for k in data if not k.startswith("_")}
    if not keys:
        return None
    if keys <= {"queries"} and not data.get("queries"):
        return None
    return data


def extract_query_rows(payload: Any) -> list[dict[str, Any]]:
    """Pull row objects out of a Query Data / Metrics Explorer response.

    Accepts the Metrics Explorer snippet shape documented in NMS Overview
    ({"data": [...]}) and the V5 Query Data wrapper ({"results":[{"data":[...]}]}).
    """
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    results = payload.get("results")
    rows: list[dict[str, Any]] = []
    if isinstance(results, list):
        for item in results:
            if isinstance(item, dict) and isinstance(item.get("data"), list):
                rows.extend(x for x in item["data"] if isinstance(x, dict))
            elif isinstance(item, dict) and "data" not in item:
                rows.append(item)
    return rows


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def row_get(row: dict[str, Any], *names: str) -> Any:
    """Look up a field under several possible names, including last_<metric>."""
    wanted = {_norm_key(n) for n in names if n}
    for key, val in row.items():
        if _norm_key(key) in wanted or _norm_key(key.removeprefix("last_")) in wanted:
            if not isinstance(val, (list, dict)):
                return val
    ts = row.get("timeseries") or row.get("timeSeries")
    if isinstance(ts, list) and ts:
        last = ts[-1]
        if isinstance(last, dict):
            for key, val in last.items():
                if _norm_key(key) in wanted and not isinstance(val, (list, dict)):
                    return val
    return None


def is_online_value(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "up", "online", "true", "yes"}:
        return True
    if text in {"0", "2", "down", "offline", "false", "no", "unknown"}:
        return False
    try:
        return int(float(text)) == 1
    except ValueError:
        return None


def snapshots_from_kentik_rows(
    system_rows: list[dict[str, Any]],
    interface_rows: list[dict[str, Any]],
    neighbor_rows: list[tuple[str, dict[str, Any]]],
    field_map: dict[str, str] | None = None,
) -> list[DeviceSnapshot]:
    """Build DeviceSnapshot objects from Metrics Explorer / Query Data rows."""
    fmap = field_map or {}
    dev_keys = [fmap.get("device_name") or "device_name", "deviceName", "sysName", "device"]
    ip_keys = [fmap.get("device_ip") or "device_ip", "deviceIp", "ip"]
    id_keys = [fmap.get("device_id") or "device_id", "deviceId"]
    ifname_keys = [fmap.get("interface_name") or "name", "interface_name", "interfaceName", "local-interface", "local_interface"]
    ifindex_keys = [fmap.get("ifindex") or "ifindex", "ifIndex"]
    online_keys = [fmap.get("online") or "online", "status"]
    oper_keys = [fmap.get("oper_status") or "oper-status", "oper_status", "operstatus", "Oper status"]
    rem_id_keys = [fmap.get("remote_id") or "neighbor-device", "neighbor_device", "remote-sysname", "remote_sysname", "remotesysname", "lldpRemSysName"]
    rem_port_keys = [fmap.get("remote_port") or "neighbor-port", "neighbor_port", "remote-port-id", "remote_port_id", "remote-port", "lldpRemPortId", "remote-port-desc"]
    rem_plat_keys = [fmap.get("remote_platform") or "neighbor-platform", "neighbor_platform", "remote-port-desc", "lldpRemPortDesc"]

    by_alias: dict[str, DeviceSnapshot] = {}

    def ensure(name: str, host: str = "") -> DeviceSnapshot:
        key = normalize_device_id(name) or name
        snap = by_alias.get(key)
        if snap is None:
            snap = DeviceSnapshot(seed_name=name, host=host or name, reachable=True, sys_name=name)
            by_alias[key] = snap
        elif host and (snap.host == snap.seed_name or snap.host == snap.sys_name):
            snap.host = host
        return snap

    for row in system_rows:
        name = _as_text(row_get(row, *dev_keys) or "")
        if not name:
            continue
        host = _as_text(row_get(row, *ip_keys) or "") or name
        snap = ensure(name, host)
        online = is_online_value(row_get(row, *online_keys))
        if online is False:
            snap.reachable = False
            snap.error = snap.error or "Kentik /system online is down"
        elif online is True:
            snap.reachable = True

    for row in interface_rows:
        name = _as_text(row_get(row, *dev_keys) or "")
        if not name:
            continue
        snap = ensure(name)
        ifname = _as_text(row_get(row, *ifname_keys) or "")
        ifindex = expand_int_enum(row_get(row, *ifindex_keys))
        if ifindex is None:
            # Synthesize a stable index from the name so edges can still key locally
            ifindex = abs(hash(ifname or name)) % 100000 + 1
        if ifname:
            snap.interfaces[ifindex] = ifname
        oper = row_get(row, *oper_keys)
        if oper is not None:
            code = expand_int_enum(oper)
            if code is None:
                label = if_oper_status_label(oper)
                code = 1 if label == "up" else 2
            snap.oper_status[ifindex] = code

    for protocol, row in neighbor_rows:
        name = _as_text(row_get(row, *dev_keys) or "")
        remote = _as_text(row_get(row, *rem_id_keys) or "")
        if not name or not remote:
            continue
        snap = ensure(name)
        ifname = _as_text(row_get(row, *ifname_keys) or "")
        ifindex = expand_int_enum(row_get(row, *ifindex_keys))
        if ifindex is None and ifname:
            # Reuse an existing ifIndex for the same name when we have one
            for idx, existing in snap.interfaces.items():
                if normalize_port(existing) == normalize_port(ifname):
                    ifindex = idx
                    break
        if ifindex is None:
            ifindex = abs(hash(ifname or remote)) % 100000 + 1
        if ifname and ifindex not in snap.interfaces:
            snap.interfaces[ifindex] = ifname
        snap.neighbors.append(
            Neighbor(
                protocol=protocol,
                local_ifindex=ifindex,
                local_port=ifname or f"ifIndex-{ifindex}",
                remote_id=remote,
                remote_port=_as_text(row_get(row, *rem_port_keys) or ""),
                remote_address="",
                remote_platform=_as_text(row_get(row, *rem_plat_keys) or ""),
            )
        )

    return list(by_alias.values())


def merge_snapshots(primary: list[DeviceSnapshot], secondary: list[DeviceSnapshot]) -> list[DeviceSnapshot]:
    """Merge two snapshot lists. Primary wins for reachability; neighbors are unioned."""
    by_alias: dict[str, DeviceSnapshot] = {}

    def aliases(snap: DeviceSnapshot) -> set[str]:
        return {a for a in {normalize_device_id(snap.seed_name), normalize_device_id(snap.sys_name), normalize_device_id(snap.host)} if a}

    def add(snap: DeviceSnapshot, overwrite_status: bool) -> None:
        existing = None
        for a in aliases(snap):
            if a in by_alias:
                existing = by_alias[a]
                break
        if existing is None:
            by_alias[normalize_device_id(snap.sys_name or snap.seed_name) or snap.seed_name] = snap
            return
        if overwrite_status:
            existing.reachable = snap.reachable
            if snap.error:
                existing.error = snap.error
            if snap.host and existing.host in {existing.seed_name, existing.sys_name}:
                existing.host = snap.host
        for idx, name in snap.interfaces.items():
            existing.interfaces.setdefault(idx, name)
        for idx, oper in snap.oper_status.items():
            if overwrite_status or idx not in existing.oper_status:
                existing.oper_status[idx] = oper
        for idx, admin in snap.admin_status.items():
            if overwrite_status or idx not in existing.admin_status:
                existing.admin_status[idx] = admin
        have = {(n.protocol, normalize_device_id(n.remote_id), normalize_port(n.local_port), normalize_port(n.remote_port)) for n in existing.neighbors}
        for neigh in snap.neighbors:
            key = (neigh.protocol, normalize_device_id(neigh.remote_id), normalize_port(neigh.local_port), normalize_port(neigh.remote_port))
            if key not in have:
                existing.neighbors.append(neigh)
                have.add(key)
        for a in aliases(snap):
            by_alias[a] = existing

    for snap in primary:
        add(snap, overwrite_status=True)
    for snap in secondary:
        add(snap, overwrite_status=False)
    # Unique by identity
    seen: set[int] = set()
    out: list[DeviceSnapshot] = []
    for snap in by_alias.values():
        if id(snap) in seen:
            continue
        seen.add(id(snap))
        out.append(snap)
    return out


def poll_kentik(options: dict[str, Any]) -> tuple[list[DeviceSnapshot], dict[str, Any]]:
    """Run pasted Show API Call queries against the Query Data method."""
    email = options.get("kentik_email") or ""
    token = options.get("kentik_token") or ""
    if not email or not token:
        raise RuntimeError("Kentik source requires KENTIK_EMAIL and KENTIK_TOKEN (or KENTIK_API_TOKEN)")
    url = kentik_query_url(options.get("kentik_region") or "US", options.get("kentik_query_url"))
    headers = kentik_auth_headers(email, token)
    timeout = float(options.get("kentik_timeout") or 60)
    field_map = options.get("kentik_field_map") or {}
    meta = {"kentik_query_url": url, "kentik_queries": []}

    def run_named(label: str, path: str | None) -> list[dict[str, Any]]:
        if not path:
            return []
        body = load_show_api_call_body(Path(path))
        if body is None:
            log.info("Kentik %s query skipped (missing or placeholder file: %s)", label, path)
            return []
        payload = kentik_http_json("POST", url, headers, body, timeout=timeout)
        rows = extract_query_rows(payload)
        meta["kentik_queries"].append({"name": label, "rows": len(rows), "file": path})
        log.info("Kentik %s query returned %d rows", label, len(rows))
        return rows

    system_rows = run_named("system", options.get("kentik_system_query"))
    iface_rows = run_named("interfaces", options.get("kentik_interfaces_query"))
    neighbors: list[tuple[str, dict[str, Any]]] = []
    for row in run_named("lldp", options.get("kentik_lldp_query")):
        neighbors.append(("LLDP", row))
    for row in run_named("cdp", options.get("kentik_cdp_query")):
        # CDP measurement path is not in public docs; only used if you supply a Show API Call file.
        neighbors.append(("CDP", row))
    snaps = snapshots_from_kentik_rows(system_rows, iface_rows, neighbors, field_map)
    meta["kentik_devices"] = len(snaps)
    meta["kentik_neighbors"] = sum(len(s.neighbors) for s in snaps)
    return snaps, meta


def list_kentik_measurements(options: dict[str, Any]) -> dict[str, Any]:
    """GET the public MetricsSchemaService catalog (not time-series data)."""
    email = options.get("kentik_email") or ""
    token = options.get("kentik_token") or ""
    if not email or not token:
        raise RuntimeError("KENTIK_EMAIL and KENTIK_TOKEN are required")
    url = kentik_schema_url(options.get("kentik_region") or "US", options.get("kentik_schema_url"))
    payload = kentik_http_json("GET", url, kentik_auth_headers(email, token), None, timeout=float(options.get("kentik_timeout") or 60))
    schema = payload.get("schema") or payload
    measurements = (schema.get("measurements") or {}) if isinstance(schema, dict) else {}
    names = sorted(measurements)
    interesting = [n for n in names if re.search(r"cdp|lldp|system|interfaces/counters", n, re.I)]
    return {"url": url, "count": len(names), "matching_cdp_lldp_system_interfaces": interesting, "all": names}


# ---------------------------------------------------------------------------
# Config, HTTP server, main loop
# ---------------------------------------------------------------------------

def load_config(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise SystemExit("PyYAML is required to read devices.yaml. pip install pyyaml")
    text = expand_env(path.read_text())
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise SystemExit("devices.yaml must be a mapping")
    return data


def devices_from_config(
    cfg: dict[str, Any],
    use_env_community_override: bool = True,
) -> tuple[list[SeedDevice], SnmpCreds, dict[str, Any]]:
    defaults_raw = (cfg.get("defaults") or {}).get("snmp") or {}
    default_creds = SnmpCreds.from_dict(defaults_raw)
    # Allow SNMP_COMMUNITY to override when the yaml still says public/placeholder
    env_comm = os.environ.get("SNMP_COMMUNITY")
    if use_env_community_override and env_comm and default_creds.community in {"public", "", "${SNMP_COMMUNITY}"}:
        default_creds.community = env_comm
    poll = (cfg.get("defaults") or {}).get("poll") or {}
    listen = (cfg.get("defaults") or {}).get("listen") or {}
    devices: list[SeedDevice] = []
    for row in cfg.get("devices") or []:
        creds = SnmpCreds.from_dict(row.get("snmp"), default_creds)
        devices.append(
            SeedDevice(
                name=str(row.get("name") or row.get("host")),
                host=str(row["host"]),
                creds=creds,
                probe_ping=bool(row.get("probe_ping", poll.get("probe_ping", False))),
            )
        )
    kentik = (cfg.get("defaults") or {}).get("kentik") or {}
    source = str(
        poll.get("source")
        or kentik.get("source")
        or os.environ.get("POLL_SOURCE")
        or "snmp"
    ).strip().lower()
    if source in {"kentik+snmp", "snmp+kentik"}:
        source = "both"
    options = {
        "interval_seconds": int(poll.get("interval_seconds") or os.environ.get("POLL_INTERVAL") or 120),
        "walk_lldp": bool(poll.get("walk_lldp", True)),
        "probe_unmanaged": bool(poll.get("probe_unmanaged", False)),
        "probe_ping": bool(poll.get("probe_ping", False)),
        "host": listen.get("host") or os.environ.get("LISTEN_HOST") or "0.0.0.0",
        "port": int(listen.get("port") or os.environ.get("LISTEN_PORT") or 8080),
        "output_dir": listen.get("output_dir") or os.environ.get("OUTPUT_DIR") or "data",
        "source": source,
        "kentik_email": expand_env(str(kentik.get("email") or os.environ.get("KENTIK_EMAIL") or "")),
        "kentik_token": expand_env(str(kentik.get("token") or os.environ.get("KENTIK_TOKEN") or os.environ.get("KENTIK_API_TOKEN") or "")),
        "kentik_region": str(kentik.get("region") or os.environ.get("KENTIK_REGION") or "US"),
        "kentik_query_url": expand_env(str(kentik.get("query_url") or os.environ.get("KENTIK_QUERY_URL") or "")),
        "kentik_schema_url": expand_env(str(kentik.get("schema_url") or os.environ.get("KENTIK_SCHEMA_URL") or "")),
        "kentik_timeout": float(kentik.get("timeout") or os.environ.get("KENTIK_TIMEOUT") or 60),
        "kentik_system_query": kentik.get("system_query") or kentik.get("queries", {}).get("system"),
        "kentik_interfaces_query": kentik.get("interfaces_query") or kentik.get("queries", {}).get("interfaces"),
        "kentik_lldp_query": kentik.get("lldp_query") or kentik.get("queries", {}).get("lldp"),
        "kentik_cdp_query": kentik.get("cdp_query") or kentik.get("queries", {}).get("cdp"),
        "kentik_field_map": kentik.get("field_map") or {},
        "snmp_fallback": bool(kentik.get("snmp_fallback", True)),
        "poll_concurrency": int(poll.get("concurrency") or os.environ.get("POLL_CONCURRENCY") or 8),
        "cache_enabled": bool(poll.get("cache_enabled", True)) and not env_flag("TOPOLOGY_CACHE_DISABLE", False),
        "cache_ttl_seconds": _cache_ttl_seconds(poll.get("cache_ttl_seconds")),
        "cache_clear": env_flag("TOPOLOGY_CACHE_CLEAR", False),
    }
    return devices, default_creds, options


def load_extra_devices(paths: list[Path]) -> list[SeedDevice]:
    """Load additional seed devices from optional YAML files (e.g. simulated network).

    Each extra file uses its own defaults.snmp without being overridden by the
    primary SNMP_COMMUNITY environment variable, so lab and simulated
    communities stay independent.
    """
    extra: list[SeedDevice] = []
    for path in paths:
        if not path.exists():
            log.warning("Extra devices file not found (skipping): %s", path)
            continue
        cfg = load_config(path)
        devs, _, _ = devices_from_config(cfg, use_env_community_override=False)
        log.info("Loaded %d extra seed device(s) from %s", len(devs), path)
        extra.extend(devs)
    return extra


class TopologyState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.payload: dict[str, Any] = graph_payload([], [], {"updated": None, "error": "not polled yet"})
        self.last_error: str = ""
        self.output_dir = Path("data")

    def update(self, payload: dict[str, Any]) -> None:
        with self.lock:
            self.payload = payload
            self.last_error = ""
        self._write_files(payload)

    def fail(self, message: str) -> None:
        with self.lock:
            self.last_error = message
            meta = dict(self.payload.get("meta") or {})
            meta["error"] = message
            self.payload = {**self.payload, "meta": meta}

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.payload))

    def _write_files(self, payload: dict[str, Any]) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.output_dir / "graph.json", payload)
        _atomic_write(self.output_dir / "nodes.json", payload.get("nodes", []))
        _atomic_write(self.output_dir / "edges.json", payload.get("edges", []))


def _atomic_write(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2) + "\n")
    tmp.replace(path)


STATE = TopologyState()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s - " + fmt, self.address_string(), *args)

    def _send(self, code: int, body: Any, content_type: str = "application/json") -> None:
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        payload = STATE.snapshot()
        if path in {"/", "/graph.json", "/graph"}:
            self._send(200, payload)
        elif path in {"/nodes.json", "/nodes"}:
            self._send(200, payload.get("nodes", []))
        elif path in {"/edges.json", "/edges"}:
            self._send(200, payload.get("edges", []))
        elif path in {"/health", "/healthz"}:
            meta = payload.get("meta") or {}
            ok = not meta.get("error") or meta.get("updated")
            self._send(
                200 if ok else 503,
                {
                    "status": "ok" if ok else "error",
                    "meta": meta,
                    "last_error": STATE.last_error,
                },
            )
        else:
            self._send(404, {"error": "not found", "paths": ["/graph.json", "/nodes.json", "/edges.json", "/health"]})


def poll_snmp_devices(devices: list[SeedDevice], options: dict[str, Any], backend: SnmpBackend) -> list[DeviceSnapshot]:
    walk_lldp = options.get("walk_lldp", True)
    concurrency = max(1, int(options.get("poll_concurrency") or 1))

    def _one(dev: SeedDevice) -> DeviceSnapshot:
        log.info("SNMP polling %s (%s)", dev.name, dev.host)
        snap = poll_device(backend, dev, walk_lldp=walk_lldp)
        if snap.reachable:
            log.info(
                "  %s sysName=%s neighbors=%d interfaces=%d",
                dev.host,
                snap.sys_name,
                len(snap.neighbors),
                len(snap.interfaces),
            )
        else:
            log.warning("  %s unreachable: %s", dev.host, snap.error)
        return snap

    if concurrency <= 1 or len(devices) <= 1:
        return [_one(dev) for dev in devices]

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(concurrency, len(devices))) as pool:
        return list(pool.map(_one, devices))


def run_poll(
    devices: list[SeedDevice],
    options: dict[str, Any],
    default_creds: SnmpCreds,
    backend: SnmpBackend | None,
) -> dict[str, Any]:
    t0 = time.time()
    source = options.get("source") or "snmp"
    kentik_snaps: list[DeviceSnapshot] = []
    snmp_snaps: list[DeviceSnapshot] = []
    kentik_meta: dict[str, Any] = {}
    if source in {"kentik", "both"}:
        kentik_snaps, kentik_meta = poll_kentik(options)
    need_snmp = source in {"snmp", "both"}
    if source == "kentik" and options.get("snmp_fallback") and devices:
        if not any(s.neighbors for s in kentik_snaps):
            log.info("No Kentik neighbor rows; falling back to SNMP for CDP/LLDP links")
            need_snmp = True
    if need_snmp:
        if backend is None:
            raise RuntimeError("SNMP backend is required for source=%s" % source)
        snmp_snaps = poll_snmp_devices(devices, options, backend)
    if kentik_snaps and snmp_snaps:
        snapshots = merge_snapshots(kentik_snaps, snmp_snaps)
    else:
        snapshots = kentik_snaps or snmp_snaps

    output_dir = Path(options.get("output_dir") or STATE.output_dir)
    STATE.output_dir = output_dir
    cache_enabled = bool(options.get("cache_enabled", True))
    cache_ttl = float(options.get("cache_ttl_seconds") or 0)
    cache = TopologyCache()
    cached_edges = 0
    if cache_enabled:
        if options.get("cache_clear"):
            clear_topology_cache(output_dir)
            options["cache_clear"] = False
        cache = TopologyCache.load(output_dir)
        active = [d.name for d in devices] + [s.seed_name for s in snapshots]
        cache.prune(active, ttl_seconds=cache_ttl)
        snapshots = apply_topology_cache(snapshots, cache, ttl_seconds=cache_ttl)
        cached_edges = sum(1 for s in snapshots for n in s.neighbors if n.cached)

    nodes, edges, meta = build_topology(
        snapshots,
        probe_unmanaged=options.get("probe_unmanaged", False),
        default_creds=default_creds,
        backend=backend if (backend is not None and options.get("probe_unmanaged")) else None,
        probe_ping=options.get("probe_ping", False),
    )
    meta["poll_seconds"] = round(time.time() - t0, 2)
    meta["source"] = source
    meta["backend"] = (backend.name if backend is not None else "kentik")
    meta.update(kentik_meta)
    if cache_enabled:
        cache.update_from_snapshots(snapshots)
        cache.prune(
            [d.name for d in devices] + [s.seed_name for s in snapshots],
            ttl_seconds=cache_ttl,
        )
        try:
            cache.save(output_dir)
        except OSError as exc:
            log.warning("Could not write topology cache: %s", exc)
        meta["cached_neighbors"] = cached_edges
        meta["cache_devices"] = len(cache.devices)
    payload = graph_payload(nodes, edges, meta)
    STATE.update(payload)
    log.info(
        "Wrote %d nodes, %d edges in %ss (source=%s)",
        len(nodes),
        len(edges),
        meta["poll_seconds"],
        source,
    )
    return payload


def serve_forever(host: str, port: int, stop: threading.Event) -> None:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.timeout = 0.5
    log.info("HTTP listening on http://%s:%s (graph.json, nodes.json, edges.json)", host, port)
    try:
        while not stop.is_set():
            httpd.handle_request()
    finally:
        httpd.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CDP/LLDP poller for Grafana Node Graph")
    parser.add_argument("--config", default=os.environ.get("DEVICES_YAML", "devices.yaml"), help="Path to devices.yaml")
    parser.add_argument(
        "--extra-config",
        action="append",
        default=[],
        help="Additional devices YAML file(s) to merge (also reads EXTRA_DEVICES_YAML, comma-separated)",
    )
    parser.add_argument("--once", action="store_true", help="Poll once, write JSON, and exit")
    parser.add_argument("--sample", action="store_true", help="Write bundled example JSON (no SNMP) and exit")
    parser.add_argument("--output-dir", default=None, help="Directory for nodes.json / edges.json / graph.json")
    parser.add_argument("--backend", default=None, help="auto, net-snmp, or pysnmp")
    parser.add_argument("--source", default=None, help="snmp (default), kentik, or both")
    parser.add_argument(
        "--list-kentik-schema",
        action="store_true",
        help="GET /nms/v202505/metrics_schema and print measurement names (catalog only)",
    )
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    parser.add_argument(
        "--clear-cache",
        action="store_true",
        help="Delete the last-known topology cache in OUTPUT_DIR before polling",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    sample_mode = args.sample or os.environ.get("SAMPLE_DATA", "").lower() in {"1", "true", "yes"}
    if sample_mode:
        out = Path(args.output_dir or os.environ.get("OUTPUT_DIR") or ("sample" if args.sample else "data"))
        STATE.output_dir = out
        nodes, edges, meta = build_topology(sample_snapshots())
        meta["note"] = "Bundled example data. Not from a real network."
        payload = graph_payload(nodes, edges, meta)
        STATE.update(payload)
        log.info("Wrote example graph to %s", out)
        if args.once or (args.sample and os.environ.get("SAMPLE_DATA", "").lower() not in {"1", "true", "yes"}):
            return 0
        # Serve the example over HTTP so Grafana can be demoed without SNMP.
        stop = threading.Event()

        def _stop(*_a: Any) -> None:
            stop.set()

        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)
        host = os.environ.get("LISTEN_HOST") or "0.0.0.0"
        port = int(os.environ.get("LISTEN_PORT") or 8080)
        serve_forever(host, port, stop)
        return 0

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        log.error("Config not found: %s (copy devices.yaml.example)", cfg_path)
        return 2
    cfg = load_config(cfg_path)
    devices, default_creds, options = devices_from_config(cfg)
    extra_raw: list[str] = list(args.extra_config or [])
    env_extra = os.environ.get("EXTRA_DEVICES_YAML", "").strip()
    if env_extra:
        extra_raw.extend(part.strip() for part in env_extra.split(",") if part.strip())
    if extra_raw:
        devices.extend(load_extra_devices([Path(p) for p in extra_raw]))
    if args.source:
        options["source"] = args.source.strip().lower()
        if options["source"] in {"kentik+snmp", "snmp+kentik"}:
            options["source"] = "both"
    if args.output_dir:
        options["output_dir"] = args.output_dir
    STATE.output_dir = Path(options["output_dir"])
    if args.clear_cache or options.get("cache_clear"):
        clear_topology_cache(STATE.output_dir)
        options["cache_clear"] = False
        log.info("Cleared topology cache in %s", STATE.output_dir)

    if args.list_kentik_schema:
        listing = list_kentik_measurements(options)
        print(json.dumps(listing, indent=2))
        log.info("Found %s measurements; CDP/LLDP/system/interface matches: %s", listing["count"], listing["matching_cdp_lldp_system_interfaces"])
        return 0

    if not devices and options.get("source") in {"snmp", None, ""}:
        log.error("No devices listed in %s", cfg_path)
        return 2
    if options.get("source") in {"kentik", "both"} and (not options.get("kentik_email") or not options.get("kentik_token")):
        log.error("Kentik source requires KENTIK_EMAIL and KENTIK_TOKEN")
        return 2

    backend: SnmpBackend | None = None
    if options.get("source") in {"snmp", "both"} or (options.get("source") == "kentik" and options.get("snmp_fallback") and devices):
        backend = choose_backend(args.backend)

    if args.once:
        run_poll(devices, options, default_creds, backend)
        return 0

    stop = threading.Event()

    def _stop(*_args: Any) -> None:
        stop.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    def loop() -> None:
        # Poll immediately, then every interval
        while not stop.is_set():
            try:
                run_poll(devices, options, default_creds, backend)
            except Exception:
                log.exception("Poll failed")
                STATE.fail("poll failed; see poller logs")
            stop.wait(max(15, int(options["interval_seconds"])))

    worker = threading.Thread(target=loop, name="poller", daemon=True)
    worker.start()
    try:
        serve_forever(options["host"], int(options["port"]), stop)
    except socket.error as exc:
        log.error("HTTP server failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
