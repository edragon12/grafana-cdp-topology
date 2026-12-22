#!/usr/bin/env python3
"""
kentik_label_sync.py - tag Kentik devices with topology labels from the CDP/LLDP map.

Reads the Node Graph JSON written by cdp_poller.py (graph.json), works out a
parent/child hierarchy with a breadth-first search (BFS) from a head-end node,
and writes these Kentik device labels:

    tier:core | tier:dist | tier:access     hop distance from the head-end (0, 1, 2+)
    headend:<head-end>                      the head-end this device hangs off
    parent:<upstream device>                the neighbour one hop closer to the head-end
    site:<site>                             optional, from --site

Those labels travel with Kentik alerts (webhooks / ServiceNow Event API), so
ServiceNow Event Management can group a storm by headend:/site: and pick the
tier:core alert as the parent. The separate companion repo
kentik-servicenow-alert-correlation uses these labels for that grouping.

SAFE BY DEFAULT: without --apply the script only reads and prints a plan
(dry run). Nothing is written to Kentik unless you pass --apply.

Kentik v6 API (same versions and shapes as kentik-api-helper):
    GET  /device/v202504beta2/device              list devices
    GET  /device/v202504beta2/device/{id}         read one device (fresh labels)
    PUT  /device/v202504beta2/device/{id}/labels  set the device's WHOLE label set
    GET  /label/v202210/labels                    list labels
    POST /label/v202210/labels                    create a label
  on https://grpc.api.kentik.com (US) or https://grpc.api.kentik.eu (EU).

PUT .../labels replaces the whole label set, so the script always reads the
device's current labels first and sends current + new. Labels you added by hand
are never removed.

Credentials come from the environment only and are never printed or logged:
    KENTIK_EMAIL, KENTIK_API_TOKEN
Optional: KENTIK_API_BASE_URL overrides the API host (testing / proxy).

Uses only the Python 3.9+ standard library.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

VERSION = "1.0.0"

DEVICE_VERSION = "v202504beta2"
LABEL_VERSION = "v202210"
DEVICES_PATH = f"/device/{DEVICE_VERSION}/device"
LABELS_PATH = f"/label/{LABEL_VERSION}/labels"
V6_HOSTS = {"us": "https://grpc.api.kentik.com", "eu": "https://grpc.api.kentik.eu"}
BASE_URL_ENV = "KENTIK_API_BASE_URL"

DEFAULT_GRAPH_URL = "http://127.0.0.1:8080/graph.json"
SAMPLE_GRAPH = Path(__file__).resolve().parent / "sample" / "graph.json"

MANAGED_KEYS = ("tier", "headend", "parent", "site")
LABEL_COLORS = {"tier": "#3274D9", "headend": "#8F3BB8", "parent": "#E0B400", "site": "#37872D"}
MAX_LABEL_LEN = 100  # Kentik label name limit (same as kentik-api-helper)

EXIT_OK, EXIT_ERROR, EXIT_PARTIAL, EXIT_USAGE = 0, 1, 2, 3


class SyncError(Exception):
    """Fatal, user-facing error."""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def is_ip(value: Any) -> bool:
    try:
        ipaddress.ip_address(str(value).strip())
        return True
    except ValueError:
        return False


def norm_ip(value: Any) -> str:
    try:
        return str(ipaddress.ip_address(str(value).strip()))
    except ValueError:
        return ""


def slugify(value: Any) -> str:
    """Lowercase, drop a domain suffix, keep [a-z0-9._-], collapse the rest to '-'."""
    text = str(value or "").strip().strip('"')
    text = re.sub(r"\([^)]*\)\s*$", "", text).strip()  # CDP "name(SERIAL)" wrapper
    text = text.lower()
    if "." in text and not is_ip(text):
        text = text.split(".", 1)[0]  # sw1.corp.local -> sw1
    text = re.sub(r"[^a-z0-9._-]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-._")
    return text


def short_name(value: Any) -> str:
    """Hostname without domain, lowercase, for matching (keeps other characters)."""
    text = str(value or "").strip().strip('"')
    text = re.sub(r"\([^)]*\)\s*$", "", text).strip().lower()
    if "." in text and not is_ip(text):
        text = text.split(".", 1)[0]
    return text


def label_key(name: str) -> str:
    return str(name or "").split(":", 1)[0].strip().lower()


def is_managed(name: str) -> bool:
    return ":" in str(name or "") and label_key(name) in MANAGED_KEYS


def to_int(value: Any) -> Optional[int]:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Topology graph
# --------------------------------------------------------------------------- #
@dataclass
class Node:
    id: str
    names: List[str] = field(default_factory=list)   # candidate hostnames
    ips: List[str] = field(default_factory=list)
    role: str = ""          # "seed" or "unmanaged" (from cdp_poller)
    status: str = ""
    neighbors: Set[str] = field(default_factory=set)

    @property
    def display(self) -> str:
        return self.names[0] if self.names else self.id

    @property
    def slug(self) -> str:
        for n in self.names + [self.id]:
            s = slugify(n)
            if s:
                return s
        return slugify(self.ips[0]) if self.ips else "unknown"


def _add_unique(lst: List[str], value: Any) -> None:
    v = str(value or "").strip()
    if v and v not in lst:
        lst.append(v)


def parse_graph(data: Any) -> Dict[str, Node]:
    """Accepts graph.json ({"nodes": [...], "edges": [...]}) or a bare node list plus nothing."""
    if isinstance(data, list):
        nodes_raw, edges_raw = data, []
    elif isinstance(data, dict):
        nodes_raw = data.get("nodes") or []
        edges_raw = data.get("edges") or []
    else:
        raise SyncError("Graph JSON must be an object with 'nodes' and 'edges'.")
    if not isinstance(nodes_raw, list) or not nodes_raw:
        raise SyncError("Graph JSON has no nodes. Is the CDP poller running and has it finished a poll?")

    nodes: Dict[str, Node] = {}
    for raw in nodes_raw:
        if not isinstance(raw, dict):
            continue
        nid = str(raw.get("id") or raw.get("title") or "").strip()
        if not nid:
            continue
        node = Node(id=nid)
        for key in ("detail__sysName", "title", "detail__seedName", "id"):
            v = raw.get(key)
            if v and not is_ip(v):
                _add_unique(node.names, re.sub(r"\s*\(unmanaged\)\s*$", "", str(v)))
        for key in ("detail__ip", "subtitle", "subTitle", "secondarystat", "secondaryStat", "id"):
            ip = norm_ip(raw.get(key, ""))
            if ip:
                _add_unique(node.ips, ip)
        node.role = str(raw.get("detail__role") or "")
        node.status = str(raw.get("detail__status") or raw.get("mainStat") or "")
        nodes[nid] = node

    for e in edges_raw:
        if not isinstance(e, dict):
            continue
        a, b = str(e.get("source") or ""), str(e.get("target") or "")
        if a in nodes and b in nodes and a != b:
            nodes[a].neighbors.add(b)
            nodes[b].neighbors.add(a)
    return nodes


def load_graph_file(path: str) -> Dict[str, Node]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return parse_graph(json.load(fh))
    except FileNotFoundError:
        raise SyncError(f"Graph file not found: {path}")
    except ValueError as e:
        raise SyncError(f"Graph file is not valid JSON ({path}): {e}")


def load_graph_url(url: str, timeout: float = 15.0) -> Dict[str, Node]:
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": f"kentik-label-sync/{VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as e:
        raise SyncError(f"Could not read {url}: {getattr(e, 'reason', e)}. "
                        "Is cdp_poller.py running? Or use --graph-file / --sample.")
    try:
        return parse_graph(json.loads(body))
    except ValueError as e:
        raise SyncError(f"{url} did not return valid JSON: {e}")


# --------------------------------------------------------------------------- #
# Head-end selection and hierarchy
# --------------------------------------------------------------------------- #
def find_node(nodes: Dict[str, Node], ref: str) -> Optional[str]:
    """Find a node by id, hostname (domain-insensitive) or IP."""
    ref = (ref or "").strip()
    if not ref:
        return None
    if ref in nodes:
        return ref
    ip = norm_ip(ref)
    if ip:
        for nid, n in nodes.items():
            if ip in n.ips:
                return nid
        return None
    low = ref.lower()
    for nid, n in nodes.items():
        if nid.lower() == low or any(x.lower() == low for x in n.names):
            return nid
    short = short_name(ref)
    for nid, n in nodes.items():
        if short_name(nid) == short or any(short_name(x) == short for x in n.names):
            return nid
    return None


_HEADEND_HINT = re.compile(r"(^|[-_])(core|head-?end|he|rtr|router|gw)([-_]|\d|$)", re.I)


def component_sizes(nodes: Dict[str, Node]) -> Dict[str, int]:
    sizes: Dict[str, int] = {}
    seen: Set[str] = set()
    for start in nodes:
        if start in seen:
            continue
        comp, q = [], deque([start])
        seen.add(start)
        while q:
            cur = q.popleft()
            comp.append(cur)
            for nb in nodes[cur].neighbors:
                if nb not in seen:
                    seen.add(nb)
                    q.append(nb)
        for c in comp:
            sizes[c] = len(comp)
    return sizes


def choose_headend(nodes: Dict[str, Node]) -> Tuple[str, str]:
    """Auto-pick: node in the largest connected component, preferring seed devices,
    then names that look like a core/head-end/router, then highest link degree,
    then name order. Returns (node id, reason)."""
    sizes = component_sizes(nodes)
    pool = [n for n in nodes.values() if n.neighbors] or list(nodes.values())

    def score(n: Node) -> Tuple:
        return (
            sizes.get(n.id, 1),
            1 if n.role != "unmanaged" else 0,
            1 if any(_HEADEND_HINT.search(x) for x in n.names + [n.id]) else 0,
            len(n.neighbors),
        )

    best = max(pool, key=lambda n: score(n) + ())
    top = [n for n in pool if score(n) == score(best)]
    pick = sorted(top, key=lambda n: n.slug)[0]
    s = score(pick)
    reason = (f"auto-selected: largest component ({s[0]} nodes), "
              f"{'seed device' if s[1] else 'unmanaged neighbour'}, "
              f"{'core/head-end-like name' if s[2] else 'no core-like name'}, "
              f"{s[3]} link(s)")
    if len(top) > 1:
        reason += f"; tie with {', '.join(sorted(n.id for n in top if n.id != pick.id))} (picked first by name)"
    return pick.id, reason


@dataclass
class Placement:
    node_id: str
    hop: Optional[int]
    parent_id: Optional[str]
    headend_id: str
    labels: List[str]


def tier_for_hop(hop: int) -> str:
    return "core" if hop == 0 else "dist" if hop == 1 else "access"


def compute_hierarchy(nodes: Dict[str, Node], headend_id: str, headend_slug: Optional[str] = None,
                      site: Optional[str] = None) -> Dict[str, Placement]:
    """BFS from the head-end. Nodes are visited in sorted order so parents are stable.
    Nodes not connected to the head-end get hop=None and no labels."""
    hslug = headend_slug or nodes[headend_id].slug
    site_slug = slugify(site) if site else ""
    hops: Dict[str, int] = {headend_id: 0}
    parents: Dict[str, Optional[str]] = {headend_id: None}
    q = deque([headend_id])
    while q:
        cur = q.popleft()
        for nb in sorted(nodes[cur].neighbors, key=lambda x: nodes[x].slug):
            if nb not in hops:
                hops[nb] = hops[cur] + 1
                parents[nb] = cur
                q.append(nb)

    out: Dict[str, Placement] = {}
    for nid, n in nodes.items():
        if nid not in hops:
            out[nid] = Placement(nid, None, None, headend_id, [])
            continue
        hop = hops[nid]
        labels = [f"tier:{tier_for_hop(hop)}", f"headend:{hslug}"]
        if parents[nid] is not None:
            labels.append(f"parent:{nodes[parents[nid]].slug}")
        if site_slug:
            labels.append(f"site:{site_slug}")
        labels = [l[:MAX_LABEL_LEN] for l in labels]
        out[nid] = Placement(nid, hop, parents[nid], headend_id, labels)
    return out


# --------------------------------------------------------------------------- #
# Kentik API client (stdlib)
# --------------------------------------------------------------------------- #
class KentikError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def hint_for_status(status: Optional[int]) -> str:
    return {
        401: "401 = authentication failed. Check KENTIK_EMAIL, KENTIK_API_TOKEN and that --region matches your portal.",
        403: "403 = not allowed. Writes need an Admin-level Kentik user.",
        404: "404 = not found.",
        429: "429 = rate limited; try again in a minute.",
    }.get(status or 0, "")


class KentikClient:
    def __init__(self, email: str, token: str, region: str = "us", base_url: Optional[str] = None,
                 timeout: float = 30.0, max_retries: int = 3, sleep: Callable[[float], None] = time.sleep,
                 opener: Optional[Callable[..., Any]] = None):
        self._email = email
        self._token = token
        self.base_url = (base_url or V6_HOSTS[region.lower()]).rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self._sleep = sleep
        self._open = opener or urllib.request.urlopen
        self.calls: List[Tuple[str, str]] = []   # (method, path) audit trail, no secrets

    def _redact(self, text: str) -> str:
        for secret in (self._token, self._email):
            if secret:
                text = text.replace(secret, "***")
        return text

    def request(self, method: str, path: str, body: Optional[dict] = None) -> Any:
        if not path.startswith("/"):
            raise KentikError("API path must start with /")
        headers = {
            "X-CH-Auth-Email": self._email,
            "X-CH-Auth-API-Token": self._token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"kentik-label-sync/{VERSION}",
        }
        data = json.dumps(body).encode("utf-8") if body is not None else None
        self.calls.append((method, path))
        attempt = 0
        while True:
            attempt += 1
            req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
            try:
                with self._open(req, timeout=self.timeout) as resp:
                    text = resp.read().decode("utf-8", errors="replace")
                    return json.loads(text) if text.strip() else None
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt <= self.max_retries:
                    try:
                        wait = float(e.headers.get("Retry-After", ""))
                    except (TypeError, ValueError):
                        wait = min(2 ** attempt, 30)
                    self._sleep(min(max(wait, 0.0), 60.0))
                    continue
                try:
                    detail = e.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    detail = ""
                msg = f"{method} {path} failed: HTTP {e.code} {detail}".strip()
                hint = hint_for_status(e.code)
                raise KentikError(self._redact(msg + (f" ({hint})" if hint else "")), e.code)
            except urllib.error.URLError as e:
                raise KentikError(self._redact(f"{method} {path} failed: {getattr(e, 'reason', e)}"))
            except ValueError as e:
                raise KentikError(f"{method} {path}: response was not JSON ({e})")

    # reads
    def list_devices(self) -> List[dict]:
        return _unwrap(self.request("GET", DEVICES_PATH), "devices")

    def get_device(self, device_id: Any) -> dict:
        return _unwrap_one(self.request("GET", f"{DEVICES_PATH}/{device_id}"), "device")

    def list_labels(self) -> List[dict]:
        return _unwrap(self.request("GET", LABELS_PATH), "labels")

    # writes (only called with --apply)
    def create_label(self, name: str, color: str) -> dict:
        return _unwrap_one(self.request("POST", LABELS_PATH, {"label": {"name": name, "color": color}}), "label")

    def set_device_labels(self, device_id: Any, ids: List[int]) -> Any:
        return self.request("PUT", f"{DEVICES_PATH}/{device_id}/labels", {"labels": [{"id": i} for i in ids]})


def _unwrap(data: Any, key: str) -> List[dict]:
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    if isinstance(data, dict) and isinstance(data.get(key), list):
        return [d for d in data[key] if isinstance(d, dict)]
    return []


def _unwrap_one(data: Any, key: str) -> dict:
    if isinstance(data, dict):
        v = data.get(key)
        return v if isinstance(v, dict) else data
    return {}


def device_label_ids(dev: dict) -> List[int]:
    out = []
    for l in dev.get("labels") or []:
        lid = to_int(l.get("id")) if isinstance(l, dict) else to_int(l)
        if lid is not None and lid not in out:
            out.append(lid)
    return out


def device_ips(dev: dict) -> List[str]:
    ips: List[str] = []
    for ip in dev.get("sendingIps") or []:
        _add_unique(ips, norm_ip(ip))
    _add_unique(ips, norm_ip(dev.get("deviceSnmpIp") or ""))
    nms = dev.get("nms")
    if isinstance(nms, dict):
        _add_unique(ips, norm_ip(nms.get("ipAddress") or ""))
    elif isinstance(nms, list):
        for n in nms:
            if isinstance(n, dict):
                _add_unique(ips, norm_ip(n.get("ipAddress") or ""))
    return [i for i in ips if i]


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #
@dataclass
class Match:
    node_id: str
    device: Optional[dict]
    how: str = ""       # "ip 192.0.2.10" / "hostname core-sw-01"
    note: str = ""


def match_devices(nodes: Dict[str, Node], devices: List[dict]) -> Dict[str, Match]:
    by_ip: Dict[str, List[dict]] = {}
    by_name: Dict[str, List[dict]] = {}
    for d in devices:
        for ip in device_ips(d):
            by_ip.setdefault(ip, []).append(d)
        nm = short_name(d.get("deviceName"))
        if nm:
            by_name.setdefault(nm, []).append(d)

    matches: Dict[str, Match] = {}
    for nid, n in nodes.items():
        found: Optional[dict] = None
        how = note = ""
        for ip in n.ips:
            cands = by_ip.get(ip) or []
            uniq = {str(c.get("id")): c for c in cands}
            if len(uniq) == 1:
                found, how = next(iter(uniq.values())), f"ip {ip}"
                break
            if len(uniq) > 1:
                note = f"IP {ip} is on {len(uniq)} Kentik devices; ambiguous"
        if found is None:
            for name in n.names + [nid]:
                cands = by_name.get(short_name(name)) or []
                uniq = {str(c.get("id")): c for c in cands}
                if len(uniq) == 1:
                    found, how = next(iter(uniq.values())), f"hostname {short_name(name)}"
                    break
                if len(uniq) > 1:
                    note = f"hostname {short_name(name)} matches {len(uniq)} Kentik devices; ambiguous"
        if found is None and not note:
            note = "not in Kentik" + (" (unmanaged neighbour)" if n.role == "unmanaged" else "")
        matches[nid] = Match(nid, found, how, note)

    # One Kentik device claimed by two topology nodes: keep neither automatic write.
    claims: Dict[str, List[str]] = {}
    for nid, m in matches.items():
        if m.device is not None:
            claims.setdefault(str(m.device.get("id")), []).append(nid)
    for dev_id, nids in claims.items():
        if len(nids) > 1:
            for nid in nids:
                matches[nid] = Match(nid, None, "", f"Kentik device {dev_id} matched by several nodes: {', '.join(nids)}")
    return matches


# --------------------------------------------------------------------------- #
# Label plan
# --------------------------------------------------------------------------- #
@dataclass
class DevicePlan:
    node_id: str
    device_id: str
    device_name: str
    existing_ids: List[int]
    existing_names: List[str]
    desired: List[str]
    add_names: List[str] = field(default_factory=list)
    remove_names: List[str] = field(default_factory=list)
    final_ids: List[int] = field(default_factory=list)       # ids known now (created labels filled in later)
    final_new_names: List[str] = field(default_factory=list)  # labels that still need to be created

    @property
    def changed(self) -> bool:
        return bool(self.add_names or self.remove_names)


def plan_device(node_id: str, dev: dict, desired: List[str], labels_by_id: Dict[int, str],
                replace_managed: bool) -> DevicePlan:
    existing_ids = device_label_ids(dev)
    existing_names = [labels_by_id.get(i, f"<label id {i}>") for i in existing_ids]
    p = DevicePlan(node_id, str(dev.get("id")), str(dev.get("deviceName") or ""), existing_ids,
                   existing_names, list(desired))
    existing_lower = {n.lower() for n in existing_names}
    desired_lower = {d.lower() for d in desired}

    keep_ids: List[int] = []
    for i, n in zip(existing_ids, existing_names):
        if replace_managed and is_managed(n) and n.lower() not in desired_lower:
            p.remove_names.append(n)
            continue
        keep_ids.append(i)

    name_to_id = {n.lower(): i for i, n in labels_by_id.items()}
    p.final_ids = list(keep_ids)
    for d in desired:
        if d.lower() in existing_lower:
            continue
        p.add_names.append(d)
        lid = name_to_id.get(d.lower())
        if lid is not None:
            if lid not in p.final_ids:
                p.final_ids.append(lid)
        else:
            p.final_new_names.append(d)
    return p


def labels_to_create(plans: Iterable[DevicePlan], labels: List[dict]) -> List[str]:
    have = {str(l.get("name", "")).lower() for l in labels}
    out: List[str] = []
    for p in plans:
        for n in p.desired:
            if n.lower() not in have and n.lower() not in [x.lower() for x in out]:
                out.append(n)
    return out


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def render_table(headers: List[str], rows: List[List[Any]]) -> str:
    cells = [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [len(h) for h in headers]
    for r in cells:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()
    sep = "  ".join("-" * w for w in widths)
    body = ["  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip() for r in cells]
    return "\n".join([line, sep] + body)


def emit_json(out, nodes, order, placement, head_id, head_slug, args, contacted, matches, creates, plans) -> None:
    out(json.dumps({
        "headend": nodes[head_id].display, "headend_label": head_slug, "site": args.site,
        "apply": bool(args.apply), "kentik_contacted": contacted,
        "nodes": [{"node": nodes[n].display, "ips": nodes[n].ips, "hop": placement[n].hop,
                   "labels": placement[n].labels,
                   "kentik_device": ((matches[n].device or {}).get("deviceName")
                                     if contacted and n in matches else None)}
                  for n in order],
        "labels_to_create": creates,
        "devices": [{"device": p.device_name, "id": p.device_id, "add": p.add_names,
                     "remove": p.remove_names} for p in plans],
    }, indent=2))


# --------------------------------------------------------------------------- #
# Main flow
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="kentik_label_sync.py",
        description="Tag Kentik devices with tier:/headend:/parent:/site: labels from the CDP topology graph. "
                    "Dry run by default; pass --apply to write.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  python3 kentik_label_sync.py --sample                                  # offline topology preview, no Kentik call unless creds are set
  python3 kentik_label_sync.py --headend core-sw-01 --site lab           # dry run against http://127.0.0.1:8080/graph.json
  python3 kentik_label_sync.py --headend core-sw-01 --site lab --apply   # create labels + merge them onto devices
""")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--graph-url", default=None, help=f"Node Graph JSON URL (default {DEFAULT_GRAPH_URL})")
    src.add_argument("--graph-file", default=None, help="Read graph.json from a file (e.g. data/graph.json)")
    src.add_argument("--sample", action="store_true", help="Use the bundled sample topology (sample/graph.json)")
    ap.add_argument("--headend", default=None, help="Head-end node name or IP (hop 0 = tier:core). Default: auto-select")
    ap.add_argument("--headend-label", default=None,
                    help="Value for headend:<value> (default: the head-end's hostname). Use this when the "
                         "Kentik alert dimension is the device IP but you want a readable head-end name.")
    ap.add_argument("--site", default=None, help="Optional site name, adds site:<site>")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default). Never writes.")
    mode.add_argument("--apply", action="store_true", help="Write to Kentik: create missing labels and merge onto devices")
    ap.add_argument("--replace-managed", action="store_true",
                    help="Remove stale tier:/headend:/parent:/site: labels that no longer match the topology. "
                         "All other labels on the device are always kept.")
    ap.add_argument("--region", choices=["us", "eu"], default="us", help="Kentik API region (default us)")
    ap.add_argument("--offline", action="store_true",
                    help="Do not contact Kentik even if credentials are set (topology preview only)")
    ap.add_argument("--json", action="store_true", help="Also print the plan as JSON at the end")
    ap.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return ap


def run(argv: Optional[List[str]] = None, out: Callable[[str], None] = print,
        env: Optional[Dict[str, str]] = None, client_factory: Optional[Callable[..., KentikClient]] = None) -> int:
    args = build_parser().parse_args(argv)
    env = os.environ if env is None else env
    apply = bool(args.apply)

    # ---- topology ----
    if args.sample:
        source = f"sample ({SAMPLE_GRAPH})"
        nodes = load_graph_file(str(SAMPLE_GRAPH))
    elif args.graph_file:
        source = args.graph_file
        nodes = load_graph_file(args.graph_file)
    else:
        source = args.graph_url or DEFAULT_GRAPH_URL
        nodes = load_graph_url(source)

    if args.headend:
        head_id = find_node(nodes, args.headend)
        if head_id is None:
            raise SyncError(f"--headend {args.headend!r} not found in the graph. Nodes: "
                            + ", ".join(sorted(nodes)))
        head_reason = "set with --headend"
    else:
        head_id, head_reason = choose_headend(nodes)
    head_slug = slugify(args.headend_label) if args.headend_label else nodes[head_id].slug
    placement = compute_hierarchy(nodes, head_id, head_slug, args.site)

    out(f"Kentik label sync v{VERSION} - {'APPLY (writes enabled)' if apply else 'DRY RUN (no writes)'}")
    out(f"Topology source : {source}  ({len(nodes)} nodes)")
    out(f"Head-end        : {nodes[head_id].display}  [{head_reason}]  -> headend:{head_slug}")
    if args.site:
        out(f"Site            : site:{slugify(args.site)}")
    out("")

    # ---- Kentik ----
    email = (env.get("KENTIK_EMAIL") or "").strip()
    token = (env.get("KENTIK_API_TOKEN") or "").strip()
    have_creds = bool(email and token) and not args.offline
    if apply and not have_creds:
        raise SyncError("--apply needs KENTIK_EMAIL and KENTIK_API_TOKEN in the environment.")

    client: Optional[KentikClient] = None
    devices: List[dict] = []
    labels: List[dict] = []
    if have_creds:
        factory = client_factory or KentikClient
        client = factory(email, token, args.region, env.get(BASE_URL_ENV) or None)
        try:
            devices = client.list_devices()
            labels = client.list_labels()
        except KentikError as e:
            raise SyncError(str(e))
        out(f"Kentik          : {client.base_url}  ({len(devices)} devices, {len(labels)} labels)")
    else:
        why = "--offline" if args.offline else "KENTIK_EMAIL / KENTIK_API_TOKEN not set"
        out(f"Kentik          : not contacted ({why}); showing computed labels only")
    out("")

    labels_by_id: Dict[int, str] = {}
    for l in labels:
        lid = to_int(l.get("id"))
        if lid is not None:
            labels_by_id[lid] = str(l.get("name") or "")

    matches = match_devices(nodes, devices) if have_creds else {}
    if have_creds:
        # The device list may not include labels; read each matched device so the preview
        # shows its real current labels (read-only).
        for nid, m in matches.items():
            if m.device is None:
                continue
            try:
                fresh = client.get_device(m.device.get("id"))
            except KentikError as e:
                raise SyncError(f"Could not read Kentik device {m.device.get('deviceName')}: {e}")
            if "labels" in fresh:
                m.device = dict(m.device, labels=fresh.get("labels") or [])

    # ---- table ----
    rows: List[List[Any]] = []
    order = sorted(nodes, key=lambda n: (placement[n].hop is None, placement[n].hop or 0, nodes[n].slug))
    plans: List[DevicePlan] = []
    for nid in order:
        n, pl = nodes[nid], placement[nid]
        parent = nodes[pl.parent_id].display if pl.parent_id else ("(head-end)" if pl.hop == 0 else "")
        row = [n.display, ", ".join(n.ips) or "-", "-" if pl.hop is None else pl.hop,
               tier_for_hop(pl.hop) if pl.hop is not None else "unreachable", parent]
        if have_creds:
            m = matches[nid]
            if m.device is not None and pl.labels:
                row.append(f"{m.device.get('deviceName')} (id {m.device.get('id')}, by {m.how})")
                plans.append(plan_device(nid, m.device, pl.labels, labels_by_id, args.replace_managed))
            elif m.device is not None:
                row.append(f"{m.device.get('deviceName')} - skipped (not connected to head-end)")
            else:
                row.append(f"- {m.note}")
        row.append(" ".join(pl.labels) or "-")
        rows.append(row)
    headers = ["Node", "IP", "Hop", "Tier", "Parent"] + (["Kentik device"] if have_creds else []) + ["Computed labels"]
    out(render_table(headers, rows))
    out("")

    unreachable = [nodes[n].display for n in order if placement[n].hop is None]
    if unreachable:
        out(f"Not connected to the head-end (no labels): {', '.join(unreachable)}")

    if not have_creds:
        out("Dry run complete. Set KENTIK_EMAIL and KENTIK_API_TOKEN to match these nodes to Kentik devices.")
        if args.json:
            emit_json(out, nodes, order, placement, head_id, head_slug, args, False, matches, [], [])
        return EXIT_OK

    creates = labels_to_create(plans, labels)
    unmatched_nodes = [nodes[n].display for n in order if matches[n].device is None]
    matched_ids = {str(matches[n].device.get("id")) for n in matches if matches[n].device is not None}
    kentik_only = [str(d.get("deviceName")) for d in devices if str(d.get("id")) not in matched_ids]

    out(f"Matched nodes       : {len(matched_ids)} of {len(nodes)}")
    out(f"Unmatched nodes     : {', '.join(unmatched_nodes) if unmatched_nodes else 'none'}")
    out(f"Kentik devices not in topology: {', '.join(kentik_only) if kentik_only else 'none'}")
    out(f"Labels to create    : {', '.join(creates) if creates else 'none'}")
    out("")

    change_rows = []
    for p in plans:
        action = "no change" if not p.changed else ("update" if apply else "would update")
        change_rows.append([
            p.device_name,
            ", ".join(p.existing_names) or "-",
            ", ".join("+" + a for a in p.add_names) + (" " if p.add_names and p.remove_names else "")
            + ", ".join("-" + r for r in p.remove_names) or "-",
            action,
        ])
    out(render_table(["Kentik device", "Current labels", "Label changes", "Action"], change_rows))
    out("")
    stale = [p for p in plans if not args.replace_managed and any(
        is_managed(nm) and nm.lower() not in {d.lower() for d in p.desired} for nm in p.existing_names)]
    if stale:
        out("Note: some devices carry tier:/headend:/parent:/site: labels that differ from this run. "
            "They are kept; add --replace-managed to replace them.")

    rc = EXIT_OK
    if not apply:
        n_changes = sum(1 for p in plans if p.changed)
        out(f"Dry run complete: {n_changes} device(s) would change, {len(creates)} label(s) would be created. "
            "Re-run with --apply to write.")
    else:
        rc = apply_plans(client, plans, creates, labels_by_id, args.replace_managed, out)

    if args.json:
        emit_json(out, nodes, order, placement, head_id, head_slug, args, True, matches, creates, plans)
    return rc


def apply_plans(client: KentikClient, plans: List[DevicePlan], creates: List[str],
                labels_by_id: Dict[int, str], replace_managed: bool, out: Callable[[str], None]) -> int:
    name_to_id = {n.lower(): i for i, n in labels_by_id.items()}
    failures = 0
    for name in creates:
        color = LABEL_COLORS.get(label_key(name), "#5340A5")
        try:
            created = client.create_label(name, color)
            lid = to_int(created.get("id"))
            if lid is None:  # fall back to re-listing
                for l in client.list_labels():
                    if str(l.get("name", "")).lower() == name.lower():
                        lid = to_int(l.get("id"))
            if lid is None:
                raise KentikError(f"created label {name} but got no id back")
            name_to_id[name.lower()] = lid
            out(f"  created label {name} (id {lid})")
        except KentikError as e:
            # Maybe created concurrently: re-list once.
            try:
                for l in client.list_labels():
                    if str(l.get("name", "")).lower() == name.lower() and to_int(l.get("id")) is not None:
                        name_to_id[name.lower()] = to_int(l.get("id"))
            except KentikError:
                pass
            if name.lower() not in name_to_id:
                failures += 1
                out(f"  ERROR creating label {name}: {e}")
                if e.status in (401, 403):
                    return EXIT_ERROR

    updated = unchanged = 0
    for p in plans:
        if not p.changed:
            unchanged += 1
            continue
        try:
            fresh = client.get_device(p.device_id)   # re-read right before writing
            current = device_label_ids(fresh)
            # Names for current ids (labels created above are in name_to_id)
            id_to_name = dict(labels_by_id)
            id_to_name.update({i: n for n, i in name_to_id.items()})
            desired_lower = {d.lower() for d in p.desired}
            final: List[int] = []
            for i in current:
                nm = id_to_name.get(i, "")
                if replace_managed and nm and is_managed(nm) and nm.lower() not in desired_lower:
                    continue
                final.append(i)
            missing = []
            for d in p.desired:
                lid = name_to_id.get(d.lower())
                if lid is None:
                    missing.append(d)
                elif lid not in final:
                    final.append(lid)
            if missing:
                failures += 1
                out(f"  SKIP {p.device_name}: label(s) unavailable: {', '.join(missing)}")
                continue
            if sorted(final) == sorted(current):
                unchanged += 1
                out(f"  {p.device_name}: already up to date")
                continue
            client.set_device_labels(p.device_id, final)
            updated += 1
            out(f"  updated {p.device_name}: {len(current)} -> {len(final)} labels")
        except KentikError as e:
            failures += 1
            out(f"  ERROR updating {p.device_name}: {e}")
            if e.status in (401, 403):
                return EXIT_ERROR
    out(f"Apply complete: {updated} device(s) updated, {unchanged} unchanged, {failures} failure(s).")
    return EXIT_OK if failures == 0 else EXIT_PARTIAL


def main(argv: Optional[List[str]] = None) -> int:
    try:
        return run(argv)
    except SyncError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
