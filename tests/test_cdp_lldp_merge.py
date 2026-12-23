#!/usr/bin/env python3
"""Tests for merging CDP and LLDP sightings of the same neighbour (MAC / chassis ID)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cdp_poller import (  # noqa: E402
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
    normalize_mac,
    parse_lldp_neighbors,
    port_match_key,
)

AP_MAC = "02112233 44 55".replace(" ", "")  # locally administered documentation MAC 02:11:22:33:44:55
OTHER_MAC = "021122334466"


def cdp(local_port, remote_id, remote_port, ip="", platform="", ifindex=1):
    return Neighbor("CDP", ifindex, local_port, remote_id, remote_port, ip, platform)


def lldp(local_port, sys_name, remote_port, desc="", chassis="", port_id="", ifindex=1):
    return Neighbor("LLDP", ifindex, local_port, sys_name, remote_port, "", desc,
                    remote_chassis_id=chassis, remote_port_id=port_id)


def shared_port_case_snapshots(chassis=AP_MAC, second_ap_chassis="021122334477"):
    """Shape of a case where one seed port sees two neighbours, with generic names and documentation addresses.

    Seed switch on fa1 sees, through an unmanaged switch behind that port:
      CDP : AP MAC (no separators), IP, "Example Cloud Managed AP", remote port "Port 0"
      LLDP: friendly AP name, no IP, truncated description, remote port eth0, chassis = AP MAC
      LLDP: a different Linux AP on the same local port
    A second seed (router) has no neighbours.
    """
    sw = DeviceSnapshot(
        seed_name="access-sw-01", host="192.0.2.30", reachable=True, sys_name="access-sw-01",
        interfaces={1: "fa1"}, oper_status={1: 1},
        neighbors=[
            cdp("fa1", AP_MAC, "Port 0", "192.0.2.31", "Example Cloud Managed AP"),
            lldp("fastethernet1", "ap-cloud-01", "eth0", "Example Cloud Managed ...", chassis=chassis, port_id="eth0"),
            lldp("fastethernet1", "ap-linux-01", "eth0", "Debian GNU/Linux 11 (bulls...",
                 chassis=second_ap_chassis, port_id="eth0"),
        ],
    )
    rtr = DeviceSnapshot(seed_name="edge-rtr-01", host="192.0.2.1", reachable=True, sys_name="edge-rtr-01")
    return [sw, rtr]


def ids(nodes):
    return sorted(n["id"] for n in nodes)


class MacFormatTests(unittest.TestCase):
    def test_formats(self):
        for v in ("021122334455", "02:11:22:33:44:55", "02-11-22-33-44-55", "0211.2233.4455",
                  "02 11 22 33 44 55", "02:11:22:33:44:55".upper(), b"\x02\x11\x22\x33\x44\x55",
                  [2, 17, 34, 51, 68, 85]):
            self.assertEqual(normalize_mac(v), AP_MAC, repr(v))

    def test_non_macs(self):
        for v in ("", None, "ap-cloud-01", "02112233445566", "192.0.2.31", "02:11:22", b"\x02\x11"):
            self.assertEqual(normalize_mac(v), "", repr(v))

    def test_port_match_key(self):
        keys = {port_match_key(p) for p in ("fa1", "Fa1", "fastethernet1", "FastEthernet1", "FastEthernet 1")}
        self.assertEqual(keys, {"fa1"})
        self.assertEqual(port_match_key("gi0/1"), port_match_key("GigabitEthernet0/1"))
        self.assertNotEqual(port_match_key("fa1"), port_match_key("fa2"))


class LldpChassisKeptTests(unittest.TestCase):
    def test_parser_keeps_chassis_and_port_id(self):
        rem = {
            "sys_name": {f"{OID_LLDP_REM_SYS_NAME}.0.1.1": "ap-cloud-01"},
            "chassis_id": {f"{OID_LLDP_REM_CHASSIS_ID}.0.1.1": "02 11 22 33 44 55"},
            "port_id": {f"{OID_LLDP_REM_PORT_ID}.0.1.1": "eth0"},
            "port_desc": {f"{OID_LLDP_REM_PORT_DESC}.0.1.1": "eth0"},
            "sys_desc": {f"{OID_LLDP_REM_SYS_DESC}.0.1.1": "Example AP"},
        }
        n = parse_lldp_neighbors(rem, {f"{OID_LLDP_LOC_PORT_ID}.1": "fa1"},
                                 {f"{OID_LLDP_LOC_PORT_DESC}.1": "fastethernet1"}, {1: "fa1"})[0]
        self.assertEqual(normalize_mac(n.remote_chassis_id), AP_MAC)
        self.assertEqual(n.remote_port_id, "eth0")


class MergeTests(unittest.TestCase):
    def test_shared_port_case_merges_to_four_nodes_two_edges(self):
        nodes, edges, meta = build_topology(shared_port_case_snapshots())
        self.assertEqual(ids(nodes), ["access-sw-01", "ap-cloud-01", "ap-linux-01", "edge-rtr-01"])
        self.assertEqual(len(edges), 2)
        by_id = {n["id"]: n for n in nodes}
        ap = by_id["ap-cloud-01"]
        self.assertEqual(ap.get("detail__ip") or ap["subtitle"], "192.0.2.31")
        self.assertEqual(ap["detail__platform"], "Example Cloud Managed AP")
        self.assertEqual(ap["detail__role"], "unmanaged")
        ap_edges = [e for e in edges if "ap-cloud-01" in {e["source"], e["target"]}]
        self.assertEqual(len(ap_edges), 1)
        self.assertEqual(ap_edges[0]["detail__protocol"], "CDP,LLDP")
        other = [e for e in edges if "ap-linux-01" in {e["source"], e["target"]}]
        self.assertEqual(len(other), 1)
        self.assertEqual(other[0]["detail__protocol"], "LLDP")
        self.assertFalse(any("edge-rtr-01" in {e["source"], e["target"]} for e in edges))

    def test_shared_port_case_chassis_in_colon_and_raw_formats(self):
        for chassis in ("02:11:22:33:44:55", "0211.2233.4455", b"\x02\x11\x22\x33\x44\x55"):
            nodes, edges, _ = build_topology(shared_port_case_snapshots(chassis=chassis))
            self.assertEqual(len(nodes), 4, repr(chassis))
            self.assertEqual(len(edges), 2, repr(chassis))

    def test_port_id_mac_used_when_chassis_is_not_mac(self):
        snaps = shared_port_case_snapshots(chassis="ap-cloud-01")
        snaps[0].neighbors[1].remote_port_id = "02-11-22-33-44-55"
        nodes, edges, _ = build_topology(snaps)
        self.assertEqual(len(nodes), 4)
        self.assertEqual(len(edges), 2)

    def test_second_device_on_same_port_stays_separate(self):
        nodes, _, _ = build_topology(shared_port_case_snapshots())
        self.assertIn("ap-linux-01", ids(nodes))
        self.assertNotIn(AP_MAC, ids(nodes))

    def test_two_same_model_aps_different_chassis_stay_separate(self):
        sw = DeviceSnapshot(
            seed_name="access-sw-01", host="192.0.2.30", reachable=True, sys_name="access-sw-01",
            interfaces={1: "fa1"}, oper_status={1: 1},
            neighbors=[
                cdp("fa1", AP_MAC, "Port 0", "192.0.2.31", "Example Cloud Managed AP"),
                cdp("fa1", OTHER_MAC, "Port 0", "192.0.2.32", "Example Cloud Managed AP"),
                lldp("fastethernet1", "ap-cloud-a", "eth0", "Example Cloud Managed ...", chassis=AP_MAC),
                lldp("fastethernet1", "ap-cloud-b", "eth0", "Example Cloud Managed ...", chassis=OTHER_MAC),
            ],
        )
        nodes, edges, _ = build_topology([sw])
        self.assertEqual(ids(nodes), ["access-sw-01", "ap-cloud-a", "ap-cloud-b"])
        self.assertEqual(len(edges), 2)
        by_id = {n["id"]: n for n in nodes}
        self.assertEqual(by_id["ap-cloud-a"].get("detail__ip") or by_id["ap-cloud-a"]["subtitle"], "192.0.2.31")
        self.assertEqual(by_id["ap-cloud-b"].get("detail__ip") or by_id["ap-cloud-b"]["subtitle"], "192.0.2.32")

    def test_same_model_different_chassis_not_merged_by_fallback(self):
        # LLDP chassis is a MAC that differs from the CDP MAC: never merge, even same port/model.
        sw = DeviceSnapshot(
            seed_name="access-sw-01", host="192.0.2.30", reachable=True, sys_name="access-sw-01",
            interfaces={1: "fa1"}, oper_status={1: 1},
            neighbors=[
                cdp("fa1", AP_MAC, "Port 0", "192.0.2.31", "Example Cloud Managed AP"),
                lldp("fastethernet1", "ap-cloud-b", "eth0", "Example Cloud Managed ...", chassis=OTHER_MAC),
            ],
        )
        nodes, edges, _ = build_topology([sw])
        self.assertEqual(ids(nodes), sorted(["access-sw-01", AP_MAC, "ap-cloud-b"]))
        self.assertEqual(len(edges), 2)


class FallbackTests(unittest.TestCase):
    def _snap(self, neighbors):
        return DeviceSnapshot(seed_name="access-sw-01", host="192.0.2.30", reachable=True,
                              sys_name="access-sw-01", interfaces={1: "fa1", 2: "fa2"},
                              oper_status={1: 1, 2: 1}, neighbors=neighbors)

    def test_fallback_missing_chassis_same_port_matching_platform(self):
        sw = self._snap([
            cdp("fa1", AP_MAC, "Port 0", "192.0.2.31", "Example Cloud Managed AP"),
            lldp("fastethernet1", "ap-cloud-01", "eth0", "Example Cloud Managed ...", chassis=""),
        ])
        nodes, edges, _ = build_topology([sw])
        self.assertEqual(ids(nodes), ["access-sw-01", "ap-cloud-01"])
        self.assertEqual(len(edges), 1)
        self.assertEqual(edges[0]["detail__protocol"], "CDP,LLDP")
        ap_n = nodes[1] if nodes[1]["id"] == "ap-cloud-01" else nodes[0]
        self.assertEqual(ap_n.get("detail__ip") or ap_n["subtitle"],
                         "192.0.2.31")

    def test_fallback_chassis_not_a_mac(self):
        sw = self._snap([
            cdp("fa1", AP_MAC, "Port 0", "192.0.2.31", "Example Cloud Managed AP"),
            lldp("Fa1", "ap-cloud-01", "eth0", "Example Cloud Managed AP", chassis="ap-cloud-01.local"),
        ])
        nodes, edges, _ = build_topology([sw])
        self.assertEqual(ids(nodes), ["access-sw-01", "ap-cloud-01"])
        self.assertEqual(len(edges), 1)

    def test_fallback_requires_same_port(self):
        sw = self._snap([
            cdp("fa1", AP_MAC, "Port 0", "192.0.2.31", "Example Cloud Managed AP"),
            lldp("fastethernet2", "ap-cloud-01", "eth0", "Example Cloud Managed ...", chassis="", ifindex=2),
        ])
        nodes, _, _ = build_topology([sw])
        self.assertEqual(len(nodes), 3)

    def test_fallback_requires_matching_platform(self):
        sw = self._snap([
            cdp("fa1", AP_MAC, "Port 0", "192.0.2.31", "Example Cloud Managed AP"),
            lldp("fastethernet1", "ap-linux-01", "eth0", "Debian GNU/Linux 11 (bulls...", chassis=""),
        ])
        nodes, _, _ = build_topology([sw])
        self.assertEqual(ids(nodes), sorted(["access-sw-01", AP_MAC, "ap-linux-01"]))

    def test_fallback_ambiguous_candidates_stay_separate(self):
        sw = self._snap([
            cdp("fa1", AP_MAC, "Port 0", "192.0.2.31", "Example Cloud Managed AP"),
            lldp("fastethernet1", "ap-cloud-a", "eth0", "Example Cloud Managed ...", chassis=""),
            lldp("fastethernet1", "ap-cloud-b", "eth0", "Example Cloud Managed ...", chassis=""),
        ])
        nodes, _, _ = build_topology([sw])
        self.assertEqual(len(nodes), 4)


class SeedMatchingTests(unittest.TestCase):
    def test_merged_neighbor_that_is_a_seed_resolves_to_seed(self):
        a = DeviceSnapshot(
            seed_name="core-sw-01", host="192.0.2.10", reachable=True, sys_name="core-sw-01",
            interfaces={1: "fa1"}, oper_status={1: 1},
            neighbors=[
                cdp("fa1", AP_MAC, "Gi0/1", "192.0.2.11", "Example switch"),
                lldp("fastethernet1", "access-sw-02.lab.example", "GigabitEthernet0/1", "Example switch",
                     chassis="02:11:22:33:44:55"),
            ],
        )
        b = DeviceSnapshot(seed_name="access-sw-02", host="192.0.2.11", reachable=True, sys_name="access-sw-02")
        nodes, edges, _ = build_topology([a, b])
        self.assertEqual(ids(nodes), ["access-sw-02", "core-sw-01"])
        self.assertEqual(len(edges), 1)
        self.assertEqual({edges[0]["source"], edges[0]["target"]}, {"core-sw-01", "access-sw-02"})


if __name__ == "__main__":
    unittest.main()
