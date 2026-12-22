#!/usr/bin/env python3
"""Unit tests for CDP/LLDP parsing, bidirectional dedupe, and Node Graph JSON."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cdp_poller import (  # noqa: E402
    COLOR_DOWN,
    COLOR_UNMANAGED,
    COLOR_UP,
    OID_CDP_ADDRESS,
    OID_CDP_ADDR_TYPE,
    OID_CDP_DEVICE_ID,
    OID_CDP_DEVICE_PORT,
    OID_CDP_PLATFORM,
    OID_IF_DESCR,
    OID_IF_NAME,
    OID_IF_OPER,
    OID_LLDP_LOC_PORT_DESC,
    OID_LLDP_LOC_PORT_ID,
    OID_LLDP_REM_CHASSIS_ID,
    OID_LLDP_REM_PORT_DESC,
    OID_LLDP_REM_PORT_ID,
    OID_LLDP_REM_SYS_DESC,
    OID_LLDP_REM_SYS_NAME,
    DeviceSnapshot,
    Neighbor,
    build_topology,
    decode_cdp_address,
    edge_pair_key,
    if_oper_status_label,
    is_oper_up,
    normalize_device_id,
    normalize_port,
    parse_cdp_neighbors,
    parse_interfaces,
    parse_lldp_neighbors,
    parse_snmp_output,
    sample_snapshots,
)


class DecodeAddressTests(unittest.TestCase):
    def test_ipv4_bytes(self) -> None:
        self.assertEqual(decode_cdp_address(bytes([192, 0, 2, 10]), 1), "192.0.2.10")

    def test_ipv4_hex_string(self) -> None:
        self.assertEqual(decode_cdp_address("C0 00 02 0A", 1), "192.0.2.10")

    def test_ipv4_colon_hex(self) -> None:
        self.assertEqual(decode_cdp_address("c0:00:02:0b", 1), "192.0.2.11")

    def test_plain_ip_string(self) -> None:
        self.assertEqual(decode_cdp_address("192.0.2.20", 1), "192.0.2.20")

    def test_empty(self) -> None:
        self.assertEqual(decode_cdp_address("", 1), "")


class StatusAndNormalizeTests(unittest.TestCase):
    def test_oper_labels(self) -> None:
        self.assertEqual(if_oper_status_label(1), "up")
        self.assertEqual(if_oper_status_label("down(2)"), "down")
        self.assertEqual(if_oper_status_label("up"), "up")
        self.assertEqual(if_oper_status_label(7), "lowerLayerDown")
        self.assertFalse(is_oper_up(2))
        self.assertTrue(is_oper_up(1))

    def test_device_id_strips_domain_and_serial(self) -> None:
        self.assertEqual(normalize_device_id("CORE-SW-01.lab.example"), "core-sw-01")
        self.assertEqual(normalize_device_id('access-sw-01(FDO1234)'), "access-sw-01")

    def test_port_abbreviation(self) -> None:
        self.assertEqual(normalize_port("GigabitEthernet1/0/1"), "Gi1/0/1")
        self.assertEqual(normalize_port("Gi1/0/1"), "Gi1/0/1")
        self.assertEqual(normalize_port("TenGigabitEthernet1/1"), "Te1/1")
        self.assertEqual(edge_pair_key("b", "Gi0/1", "a", "GigabitEthernet0/2")[0], "a")


class SnmpOutputParseTests(unittest.TestCase):
    def test_typical_walk(self) -> None:
        text = """
.1.3.6.1.4.1.9.9.23.1.2.1.1.6.2.1 = STRING: "core-sw-01.lab.example"
.1.3.6.1.4.1.9.9.23.1.2.1.1.7.2.1 = STRING: GigabitEthernet1/0/1
.1.3.6.1.4.1.9.9.23.1.2.1.1.4.2.1 = Hex-STRING: C0 00 02 0A
.1.3.6.1.2.1.2.2.1.8.2 = INTEGER: up(1)
"""
        parsed = parse_snmp_output(text)
        self.assertEqual(parsed["1.3.6.1.4.1.9.9.23.1.2.1.1.6.2.1"], "core-sw-01.lab.example")
        self.assertEqual(parsed["1.3.6.1.4.1.9.9.23.1.2.1.1.7.2.1"], "GigabitEthernet1/0/1")
        self.assertEqual(parsed["1.3.6.1.4.1.9.9.23.1.2.1.1.4.2.1"], "C0 00 02 0A")
        self.assertEqual(parsed["1.3.6.1.2.1.2.2.1.8.2"], 1)


class CdpParseTests(unittest.TestCase):
    def test_cdp_cache_table(self) -> None:
        interfaces, oper = parse_interfaces(
            {f"{OID_IF_NAME}.2": "Gi0/1", f"{OID_IF_NAME}.3": "Gi0/2"},
            {f"{OID_IF_DESCR}.2": "GigabitEthernet0/1"},
            {f"{OID_IF_OPER}.2": 1, f"{OID_IF_OPER}.3": 2},
        )
        self.assertEqual(interfaces[2], "Gi0/1")
        self.assertEqual(oper[3], 2)

        walks = {
            "device_id": {f"{OID_CDP_DEVICE_ID}.2.1": "core-sw-01"},
            "device_port": {f"{OID_CDP_DEVICE_PORT}.2.1": "Gi1/0/1"},
            "address": {f"{OID_CDP_ADDRESS}.2.1": bytes([192, 0, 2, 10])},
            "addr_type": {f"{OID_CDP_ADDR_TYPE}.2.1": 1},
            "platform": {f"{OID_CDP_PLATFORM}.2.1": "catalyst"},
        }
        neighbors = parse_cdp_neighbors(walks, interfaces)
        self.assertEqual(len(neighbors), 1)
        n = neighbors[0]
        self.assertEqual(n.protocol, "CDP")
        self.assertEqual(n.local_ifindex, 2)
        self.assertEqual(n.local_port, "Gi0/1")
        self.assertEqual(n.remote_id, "core-sw-01")
        self.assertEqual(n.remote_port, "Gi1/0/1")
        self.assertEqual(n.remote_address, "192.0.2.10")
        self.assertEqual(n.remote_platform, "catalyst")


class LldpParseTests(unittest.TestCase):
    def test_lldp_rem_table_maps_local_port(self) -> None:
        rem = {
            "sys_name": {f"{OID_LLDP_REM_SYS_NAME}.0.24.1": "access-sw-01"},
            "chassis_id": {f"{OID_LLDP_REM_CHASSIS_ID}.0.24.1": "00:11:22:33:44:55"},
            "port_id": {f"{OID_LLDP_REM_PORT_ID}.0.24.1": "Gi1/0/24"},
            "port_desc": {f"{OID_LLDP_REM_PORT_DESC}.0.24.1": "uplink"},
            "sys_desc": {f"{OID_LLDP_REM_SYS_DESC}.0.24.1": "access switch"},
        }
        loc_id = {f"{OID_LLDP_LOC_PORT_ID}.24": "1/0/2"}
        loc_desc = {f"{OID_LLDP_LOC_PORT_DESC}.24": "GigabitEthernet1/0/2"}
        neighbors = parse_lldp_neighbors(rem, loc_id, loc_desc, {24: "Gi1/0/2"})
        self.assertEqual(len(neighbors), 1)
        self.assertEqual(neighbors[0].protocol, "LLDP")
        self.assertEqual(neighbors[0].local_port, "GigabitEthernet1/0/2")
        self.assertEqual(neighbors[0].remote_id, "access-sw-01")
        self.assertEqual(neighbors[0].remote_port, "uplink")


class TopologyTests(unittest.TestCase):
    def test_sample_graph_fields_and_colors(self) -> None:
        nodes, edges, meta = build_topology(sample_snapshots())
        by_id = {n["id"]: n for n in nodes}
        self.assertIn("edge-fw-01", by_id)
        self.assertIn("core-sw-01", by_id)
        self.assertIn("access-sw-01", by_id)
        self.assertIn("access-sw-02", by_id)
        self.assertIn("ap-floor1-01", by_id)
        self.assertIn("wan-peer-01", by_id)

        self.assertEqual(by_id["edge-fw-01"]["color"], COLOR_UP)
        self.assertEqual(by_id["access-sw-02"]["color"], COLOR_DOWN)
        self.assertEqual(by_id["ap-floor1-01"]["color"], COLOR_UNMANAGED)
        self.assertEqual(by_id["ap-floor1-01"]["mainstat"], "Unmanaged")
        # Official + Infinity field names both present
        self.assertEqual(by_id["edge-fw-01"]["mainStat"], "Up")
        self.assertEqual(by_id["edge-fw-01"]["subTitle"], by_id["edge-fw-01"]["subtitle"])

        # Bidirectional edge between edge-fw and core collapsed to one
        fw_core = [
            e
            for e in edges
            if {e["source"], e["target"]} == {"edge-fw-01", "core-sw-01"}
        ]
        self.assertEqual(len(fw_core), 1)
        # Port abbreviation: Gi0/1 vs GigabitEthernet0/1
        self.assertIn("Gi0/1", fw_core[0]["mainstat"] + fw_core[0]["id"])

        # Down link core Gi1/0/3 <-> access-sw-02 (access is down, no remote oper;
        # local oper on core is down(2) if we only have the core side)
        down = [e for e in edges if e["secondarystat"] == "Down"]
        # access-sw-02 is unreachable so the only discovery of that link is from core, oper=down
        self.assertTrue(any("access-sw-02" in {e["source"], e["target"]} for e in down))

        # CDP + implied reverse of same ports must not duplicate
        access_core = [
            e
            for e in edges
            if {e["source"], e["target"]} == {"core-sw-01", "access-sw-01"}
        ]
        self.assertEqual(len(access_core), 1)
        self.assertEqual(access_core[0]["color"], COLOR_UP)

        self.assertGreaterEqual(meta["nodes"], 6)
        self.assertGreaterEqual(meta["edges"], 4)

        # Required Node Graph fields
        for n in nodes:
            self.assertIn("id", n)
            self.assertIn("title", n)
        for e in edges:
            self.assertIn("id", e)
            self.assertIn("source", e)
            self.assertIn("target", e)

    def test_cdp_and_lldp_same_link_deduped(self) -> None:
        a = DeviceSnapshot(
            seed_name="sw-a",
            host="192.0.2.1",
            reachable=True,
            sys_name="sw-a",
            interfaces={1: "Gi1/0/1"},
            oper_status={1: 1},
            neighbors=[
                Neighbor("CDP", 1, "Gi1/0/1", "sw-b", "Gi1/0/2", "192.0.2.2", ""),
                Neighbor("LLDP", 1, "GigabitEthernet1/0/1", "sw-b.lab.example", "GigabitEthernet1/0/2", "", ""),
            ],
        )
        b = DeviceSnapshot(
            seed_name="sw-b",
            host="192.0.2.2",
            reachable=True,
            sys_name="sw-b",
            interfaces={2: "Gi1/0/2"},
            oper_status={2: 1},
            neighbors=[
                Neighbor("CDP", 2, "Gi1/0/2", "sw-a", "Gi1/0/1", "192.0.2.1", ""),
            ],
        )
        nodes, edges, _meta = build_topology([a, b])
        self.assertEqual(len(nodes), 2)
        self.assertEqual(len(edges), 1)
        self.assertIn("CDP", edges[0]["detail__protocol"])
        self.assertIn("LLDP", edges[0]["detail__protocol"])

    def test_json_roundtrip(self) -> None:
        nodes, edges, meta = build_topology(sample_snapshots())
        payload = {"nodes": nodes, "edges": edges, "meta": meta}
        text = json.dumps(payload)
        loaded = json.loads(text)
        self.assertEqual(len(loaded["nodes"]), len(nodes))
        self.assertEqual({n["id"] for n in loaded["nodes"]}, {n["id"] for n in nodes})


if __name__ == "__main__":
    unittest.main()

from cdp_poller import (
    extract_query_rows,
    is_online_value,
    kentik_query_url,
    load_show_api_call_body,
    merge_snapshots,
    snapshots_from_kentik_rows,
)


class KentikParseTests(unittest.TestCase):
    def test_extract_rows_nms_overview_shape(self) -> None:
        payload = {
            "data": [
                {
                    "device_name": "edge-fw-01",
                    "name": "Gi0/1",
                    "ifindex": 2,
                    "last_oper-status": 1,
                }
            ]
        }
        rows = extract_query_rows(payload)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["device_name"], "edge-fw-01")

    def test_extract_rows_v5_results_wrapper(self) -> None:
        payload = {"results": [{"bucket": "A", "data": [{"device_name": "core-sw-01", "online": 1}]}]}
        rows = extract_query_rows(payload)
        self.assertEqual(rows[0]["device_name"], "core-sw-01")

    def test_online_and_oper_snapshots(self) -> None:
        system = [
            {"device_name": "edge-fw-01", "device_ip": "192.0.2.1", "online": 1},
            {"device_name": "access-sw-02", "device_ip": "192.0.2.12", "last_online": 0},
        ]
        ifaces = [
            {"device_name": "edge-fw-01", "name": "Gi0/1", "ifindex": 2, "oper-status": 1},
            {"device_name": "edge-fw-01", "name": "Gi0/0", "ifindex": 1, "oper-status": "down"},
        ]
        neighbors = [
            (
                "LLDP",
                {
                    "device_name": "edge-fw-01",
                    "name": "Gi0/1",
                    "ifindex": 2,
                    "neighbor-device": "core-sw-01",
                    "neighbor-port": "Gi1/0/1",
                },
            )
        ]
        snaps = snapshots_from_kentik_rows(system, ifaces, neighbors)
        by_name = {s.sys_name: s for s in snaps}
        self.assertTrue(by_name["edge-fw-01"].reachable)
        self.assertFalse(by_name["access-sw-02"].reachable)
        self.assertEqual(by_name["edge-fw-01"].interfaces[2], "Gi0/1")
        self.assertEqual(by_name["edge-fw-01"].oper_status[1], 2)
        self.assertEqual(by_name["edge-fw-01"].oper_status[2], 1)
        self.assertEqual(len(by_name["edge-fw-01"].neighbors), 1)
        self.assertEqual(by_name["edge-fw-01"].neighbors[0].protocol, "LLDP")
        self.assertEqual(by_name["edge-fw-01"].neighbors[0].remote_id, "core-sw-01")

    def test_merge_uses_kentik_status_and_snmp_neighbors(self) -> None:
        kentik = snapshots_from_kentik_rows(
            [{"device_name": "core-sw-01", "device_ip": "192.0.2.10", "online": 1}],
            [{"device_name": "core-sw-01", "name": "Gi1/0/1", "ifindex": 1, "oper-status": 1}],
            [],
        )
        snmp = [
            DeviceSnapshot(
                seed_name="core-sw-01",
                host="192.0.2.10",
                reachable=False,
                sys_name="core-sw-01",
                interfaces={1: "GigabitEthernet1/0/1"},
                oper_status={1: 1},
                neighbors=[Neighbor("CDP", 1, "Gi1/0/1", "edge-fw-01", "Gi0/1", "192.0.2.1", "")],
                error="SNMP timeout",
            )
        ]
        merged = merge_snapshots(kentik, snmp)
        self.assertEqual(len(merged), 1)
        self.assertTrue(merged[0].reachable)
        self.assertEqual(len(merged[0].neighbors), 1)
        self.assertEqual(merged[0].neighbors[0].protocol, "CDP")

    def test_placeholder_query_file_skipped(self) -> None:
        path = Path("/tmp/kentik-placeholder.json")
        path.write_text('{"_comment": "paste Show API Call JSON here", "queries": []}\n')
        self.assertIsNone(load_show_api_call_body(path))
        path.write_text('{"queries": [{"query": {"metric": "online"}}]}\n')
        self.assertIsNotNone(load_show_api_call_body(path))

    def test_region_urls(self) -> None:
        self.assertEqual(kentik_query_url("US"), "https://api.kentik.com/api/v5/query/topXdata")
        self.assertEqual(kentik_query_url("EU"), "https://api.kentik.eu/api/v5/query/topXdata")
        self.assertEqual(
            kentik_query_url("US", "https://api.kentik.com/api/next/v5/query/topXdata"),
            "https://api.kentik.com/api/next/v5/query/topXdata",
        )
        self.assertTrue(is_online_value(1))
        self.assertFalse(is_online_value("down"))
