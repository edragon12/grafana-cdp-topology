#!/usr/bin/env python3
"""Tests for the map layout improvements: tier-ordered edges, tier labels,
nodeRadius, highlighted outages, and the full-width Layered dashboard."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cdp_poller as poller  # noqa: E402


def snap(name: str, host: str, neighbors: list[tuple[str, str, str]], reachable: bool = True,
         opers: dict[int, int] | None = None) -> poller.DeviceSnapshot:
    ifaces = {i + 1: lp for i, (_r, lp, _rp) in enumerate(neighbors)}
    return poller.DeviceSnapshot(
        seed_name=name,
        host=host,
        reachable=reachable,
        sys_name=name if reachable else name,
        sys_descr="",
        interfaces=ifaces,
        oper_status=opers if opers is not None else {i: 1 for i in ifaces},
        neighbors=[poller.Neighbor("CDP", i + 1, lp, r, rp, "", "") for i, (r, lp, rp) in enumerate(neighbors)],
    )


class TierInferenceTests(unittest.TestCase):
    def test_tier_ranks_from_names(self) -> None:
        cases = {
            "site-a-core-01": (0, "Core"),
            "headend-01": (0, "Core"),
            "spine-02": (0, "Core"),
            "core-sw-01": (0, "Core"),
            "site-b-dist-02": (1, "Dist"),
            "agg-sw-01": (1, "Dist"),
            "edgerouter-x-sfp-6-port": (1, "Router"),
            "rtr-01": (1, "Router"),
            "site-a-acc-03": (2, "Access"),
            "access-sw-01": (2, "Access"),
            "switch864779": (2, "Switch"),
            "site-a-ap-05": (3, "AP"),
            "ap-floor1-01": (3, "AP"),
            "tullyap-mr34": (3, "AP"),
            "meraki_ap": (3, "AP"),
            "Express7-OfficeAP": (3, "AP"),
            "unknown-box": (2, "Switch"),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(poller.infer_tier(name), expected)

    def test_first_named_text_wins_then_fallback(self) -> None:
        self.assertEqual(poller.infer_tier("", "site-a-dist-01", "core switch"), (1, "Dist"))
        self.assertEqual(poller.infer_tier("", "", ""), (2, "Switch"))


class LayoutFieldsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.nodes, self.edges, _ = poller.build_topology(poller.sample_snapshots())
        self.by_id = {n["id"]: n for n in self.nodes}

    def test_edges_point_downstream_core_to_access_to_ap(self) -> None:
        pairs = {(e["source"], e["target"]) for e in self.edges}
        self.assertIn(("core-sw-01", "access-sw-01"), pairs)
        self.assertIn(("core-sw-01", "access-sw-02"), pairs)
        self.assertIn(("access-sw-01", "ap-floor1-01"), pairs)
        self.assertIn(("access-sw-01", "ap-floor1-02"), pairs)
        # No edge points upstream
        for e in self.edges:
            rs = poller.infer_tier(e["source"])[0]
            rt = poller.infer_tier(e["target"])[0]
            self.assertLessEqual(rs, rt, e)

    def test_port_label_follows_source_target_order(self) -> None:
        e = next(e for e in self.edges if (e["source"], e["target"]) == ("core-sw-01", "access-sw-01"))
        self.assertEqual(e["mainstat"], "GigabitEthernet1/0/2 ↔ Gi1/0/24")
        self.assertEqual(e["mainStat"], e["mainstat"])

    def test_node_labels_do_not_repeat_ip(self) -> None:
        core = self.by_id["core-sw-01"]
        self.assertEqual(core["title"], "core-sw-01")
        self.assertEqual(core["subtitle"], "192.0.2.10")
        self.assertEqual(core["mainstat"], "Warning")  # its port to access-sw-02 is down
        self.assertEqual(core["secondarystat"], "Core")
        self.assertEqual(core["secondaryStat"], "Core")
        for n in self.nodes:
            self.assertNotEqual(n["secondarystat"], n["subtitle"], n["id"])
            self.assertNotIn("detail__status", n)
            self.assertNotIn("detail__sysName", n)
        self.assertEqual(self.by_id["ap-floor1-01"]["secondarystat"], "Neighbor")
        # kentik_label_sync.py still tells seeds from unmanaged neighbours
        self.assertEqual(core["detail__role"], "seed")
        self.assertEqual(self.by_id["ap-floor1-01"]["detail__role"], "unmanaged")

    def test_node_radius_by_tier(self) -> None:
        self.assertEqual(self.by_id["core-sw-01"]["nodeRadius"], 42)
        self.assertEqual(self.by_id["access-sw-01"]["nodeRadius"], 32)
        self.assertEqual(self.by_id["ap-floor1-01"]["nodeRadius"], 28)
        self.assertEqual(self.by_id["edge-fw-01"]["nodeRadius"], 32)

    def test_down_node_and_edge_highlighted(self) -> None:
        self.assertTrue(self.by_id["access-sw-02"]["highlighted"])
        # Warning stays unhighlighted: Grafana 12.4 fills highlighted nodes #a00 red.
        self.assertFalse(self.by_id["core-sw-01"]["highlighted"])
        self.assertEqual(self.by_id["core-sw-01"]["color"], poller.COLOR_WARN)
        self.assertFalse(self.by_id["access-sw-01"]["highlighted"])
        self.assertEqual(self.by_id["access-sw-02"]["detail__error"], "SNMP timeout")
        down = [e for e in self.edges if e["secondarystat"] == "Down"]
        self.assertTrue(down)
        self.assertTrue(all(e["highlighted"] for e in down))
        self.assertTrue(all(not e["highlighted"] for e in self.edges if e["secondarystat"] == "Up"))

    def test_no_internal_fields_leak(self) -> None:
        self.assertFalse(any("_tier" in n for n in self.nodes))


class SameTierOrderingTests(unittest.TestCase):
    def test_same_tier_links_alphabetical(self) -> None:
        a = snap("site-b-core-01", "192.0.2.24", [("site-a-core-01", "Te1/0/1", "Te1/0/1")])
        b = snap("site-a-core-01", "192.0.2.11", [("site-b-core-01", "Te1/0/1", "Te1/0/1")])
        _nodes, edges, _ = poller.build_topology([a, b])
        self.assertEqual(len(edges), 1)
        self.assertEqual((edges[0]["source"], edges[0]["target"]), ("site-a-core-01", "site-b-core-01"))

    def test_reverse_sighting_swaps_port_labels(self) -> None:
        # Only the access switch reports the link, so the sighting is acc -> core.
        acc = snap("site-a-acc-01", "192.0.2.15", [("site-a-dist-01", "Gi1/1/1", "Gi1/0/1")])
        dist = snap("site-a-dist-01", "192.0.2.13", [])
        _nodes, edges, _ = poller.build_topology([acc, dist])
        self.assertEqual(len(edges), 1)
        self.assertEqual((edges[0]["source"], edges[0]["target"]), ("site-a-dist-01", "site-a-acc-01"))
        self.assertEqual(edges[0]["mainstat"], "Gi1/0/1 ↔ Gi1/1/1")


class DashboardLayoutTests(unittest.TestCase):
    def test_dashboard_layered_full_width(self) -> None:
        dash = json.loads((ROOT / "grafana" / "dashboards" / "cdp-topology.json").read_text(encoding="utf-8"))
        by = {p["id"]: p for p in dash["panels"]}
        self.assertEqual(by[2]["type"], "nodeGraph")
        self.assertEqual(by[2]["options"]["layoutAlgorithm"], "layered")
        self.assertEqual(by[1]["gridPos"], {"h": 4, "w": 24, "x": 0, "y": 0})
        self.assertEqual(by[2]["gridPos"], {"h": 22, "w": 24, "x": 0, "y": 4})
        self.assertEqual(by[3]["gridPos"], {"h": 12, "w": 12, "x": 0, "y": 26})
        self.assertEqual(by[4]["gridPos"], {"h": 12, "w": 12, "x": 12, "y": 26})
        self.assertEqual(by[5]["gridPos"]["y"], 38)
        rename = by[3]["transformations"][0]["options"]["renameByName"]
        self.assertEqual(rename["subtitle"], "Address")
        self.assertEqual(rename["secondarystat"], "Role")


if __name__ == "__main__":
    unittest.main()
