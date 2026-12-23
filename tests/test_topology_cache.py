#!/usr/bin/env python3
"""Last-known CDP/LLDP topology cache: outages, restarts, recovery, and pruning."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cdp_poller as poller  # noqa: E402


def snap(
    name: str,
    host: str,
    neighbors: list[tuple[str, str, str]] | None = None,
    reachable: bool = True,
    sys_descr: str = "Example switch",
    opers: dict[int, int] | None = None,
) -> poller.DeviceSnapshot:
    neighbors = neighbors or []
    ifaces = {i + 1: lp for i, (_r, lp, _rp) in enumerate(neighbors)}
    return poller.DeviceSnapshot(
        seed_name=name,
        host=host,
        reachable=reachable,
        sys_name=name if reachable else "",
        sys_descr=sys_descr if reachable else "",
        cdp_device_id=name if reachable else "",
        interfaces=ifaces if reachable else {},
        oper_status=(opers if opers is not None else {i: 1 for i in ifaces}) if reachable else {},
        neighbors=[
            poller.Neighbor("CDP", i + 1, lp, remote, rp, host, sys_descr)
            for i, (remote, lp, rp) in enumerate(neighbors)
        ],
        error="" if reachable else "SNMP timeout",
    )


def down_snap(name: str, host: str) -> poller.DeviceSnapshot:
    return snap(name, host, reachable=False)


def edge_between(edges: list[dict], a: str, b: str) -> dict:
    hits = [e for e in edges if {e["source"], e["target"]} == {a, b}]
    if len(hits) != 1:
        raise AssertionError(f"expected one edge {a}--{b}, got {len(hits)}")
    return hits[0]


def seed(name: str, host: str) -> poller.SeedDevice:
    return poller.SeedDevice(name=name, host=host, creds=poller.SnmpCreds())


HEALTHY = [
    snap("site-a-core-01", "192.0.2.11", [
        ("site-a-dist-01", "Te1/0/1", "Te1/1/1"),
        ("site-b-core-01", "Te1/0/24", "Te1/0/24"),
    ]),
    snap("site-a-dist-01", "192.0.2.13", [
        ("site-a-core-01", "Te1/1/1", "Te1/0/1"),
        ("site-a-acc-01", "Gi1/0/1", "Gi1/1/1"),
    ]),
    snap("site-a-acc-01", "192.0.2.15", [
        ("site-a-dist-01", "Gi1/1/1", "Gi1/0/1"),
    ]),
    snap("site-b-core-01", "192.0.2.24", [
        ("site-a-core-01", "Te1/0/24", "Te1/0/24"),
        ("site-b-acc-01", "Gi1/0/1", "Gi1/1/1"),
    ]),
    snap("site-b-acc-01", "192.0.2.28", [
        ("site-b-core-01", "Gi1/1/1", "Gi1/0/1"),
    ]),
]


def healthy_cache() -> poller.TopologyCache:
    cache = poller.TopologyCache()
    cache.update_from_snapshots(HEALTHY, now=1_700_000_000)
    return cache


class TopologyCacheOutageTests(unittest.TestCase):
    def test_single_device_down_keeps_edges_marked_down(self) -> None:
        cache = healthy_cache()
        live = [
            snap("site-a-core-01", "192.0.2.11", [
                ("site-a-dist-01", "Te1/0/1", "Te1/1/1"),
                ("site-b-core-01", "Te1/0/24", "Te1/0/24"),
            ], opers={1: 1, 2: 1}),
            down_snap("site-a-dist-01", "192.0.2.13"),
            snap("site-a-acc-01", "192.0.2.15", [
                ("site-a-dist-01", "Gi1/1/1", "Gi1/0/1"),
            ]),
            snap("site-b-core-01", "192.0.2.24", [
                ("site-a-core-01", "Te1/0/24", "Te1/0/24"),
                ("site-b-acc-01", "Gi1/0/1", "Gi1/1/1"),
            ]),
            snap("site-b-acc-01", "192.0.2.28", [
                ("site-b-core-01", "Gi1/1/1", "Gi1/0/1"),
            ]),
        ]
        merged = poller.apply_topology_cache(live, cache)
        nodes, edges, _meta = poller.build_topology(merged)
        by_id = {n["id"]: n for n in nodes}
        self.assertEqual(by_id["site-a-dist-01"]["mainstat"], "Down")
        self.assertEqual(by_id["site-a-dist-01"]["color"], poller.COLOR_DOWN)
        self.assertEqual(by_id["site-a-dist-01"]["detail__platform"], "Example switch")
        core_dist = edge_between(edges, "site-a-core-01", "site-a-dist-01")
        dist_acc = edge_between(edges, "site-a-dist-01", "site-a-acc-01")
        self.assertEqual(core_dist["secondarystat"], "Down")
        self.assertEqual(core_dist["color"], poller.COLOR_DOWN)
        self.assertTrue(core_dist["highlighted"])
        self.assertEqual(dist_acc["secondarystat"], "Down")
        self.assertEqual(dist_acc["color"], poller.COLOR_DOWN)
        wan = edge_between(edges, "site-a-core-01", "site-b-core-01")
        self.assertEqual(wan["secondarystat"], "Up")
        self.assertEqual(wan["color"], poller.COLOR_UP)

    def test_site_outage_keeps_internal_and_wan_edges(self) -> None:
        cache = healthy_cache()
        live = [
            snap("site-a-core-01", "192.0.2.11", [
                ("site-a-dist-01", "Te1/0/1", "Te1/1/1"),
            ], opers={1: 1, 2: 2}),
            snap("site-a-dist-01", "192.0.2.13", [
                ("site-a-core-01", "Te1/1/1", "Te1/0/1"),
                ("site-a-acc-01", "Gi1/0/1", "Gi1/1/1"),
            ]),
            snap("site-a-acc-01", "192.0.2.15", [
                ("site-a-dist-01", "Gi1/1/1", "Gi1/0/1"),
            ]),
            down_snap("site-b-core-01", "192.0.2.24"),
            down_snap("site-b-acc-01", "192.0.2.28"),
        ]
        # Up site-a core also dropped the down WAN neighbour from its live table.
        merged = poller.apply_topology_cache(live, cache)
        nodes, edges, _meta = poller.build_topology(merged)
        by_id = {n["id"]: n for n in nodes}
        self.assertEqual(by_id["site-b-core-01"]["mainstat"], "Down")
        self.assertEqual(by_id["site-b-acc-01"]["mainstat"], "Down")
        wan = edge_between(edges, "site-a-core-01", "site-b-core-01")
        internal = edge_between(edges, "site-b-core-01", "site-b-acc-01")
        self.assertEqual(wan["secondarystat"], "Down")
        self.assertEqual(wan["color"], poller.COLOR_DOWN)
        self.assertTrue(wan["highlighted"])
        self.assertEqual(internal["secondarystat"], "Down")
        self.assertEqual(internal["color"], poller.COLOR_DOWN)
        self.assertEqual(len(edges), 4)
        site_a = edge_between(edges, "site-a-core-01", "site-a-dist-01")
        self.assertEqual(site_a["secondarystat"], "Up")

    def test_up_device_dropping_down_neighbor_keeps_wan_edge(self) -> None:
        cache = healthy_cache()
        live = [
            # site-a-core-01 is up but no longer lists site-b-core-01
            snap("site-a-core-01", "192.0.2.11", [
                ("site-a-dist-01", "Te1/0/1", "Te1/1/1"),
            ], opers={1: 1, 2: 2}),
            snap("site-a-dist-01", "192.0.2.13", [
                ("site-a-core-01", "Te1/1/1", "Te1/0/1"),
                ("site-a-acc-01", "Gi1/0/1", "Gi1/1/1"),
            ]),
            snap("site-a-acc-01", "192.0.2.15", [
                ("site-a-dist-01", "Gi1/1/1", "Gi1/0/1"),
            ]),
            down_snap("site-b-core-01", "192.0.2.24"),
            snap("site-b-acc-01", "192.0.2.28", [
                ("site-b-core-01", "Gi1/1/1", "Gi1/0/1"),
            ]),
        ]
        merged = poller.apply_topology_cache(live, cache)
        _nodes, edges, _meta = poller.build_topology(merged)
        wan = edge_between(edges, "site-a-core-01", "site-b-core-01")
        self.assertEqual(wan["secondarystat"], "Down")
        self.assertEqual(wan["color"], poller.COLOR_DOWN)
        self.assertTrue(wan["highlighted"])
        self.assertEqual(wan.get("detail__cached"), "true")


class TopologyCachePersistenceTests(unittest.TestCase):
    def test_cache_roundtrip_from_output_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            cache = healthy_cache()
            cache.save(out)
            loaded = poller.TopologyCache.load(out)
            self.assertIn("site-b-core-01", loaded.devices)
            self.assertEqual(loaded.devices["site-a-core-01"]["sys_name"], "site-a-core-01")
            live = [
                snap("site-a-core-01", "192.0.2.11", [
                    ("site-a-dist-01", "Te1/0/1", "Te1/1/1"),
                ]),
                snap("site-a-dist-01", "192.0.2.13", [
                    ("site-a-core-01", "Te1/1/1", "Te1/0/1"),
                    ("site-a-acc-01", "Gi1/0/1", "Gi1/1/1"),
                ]),
                snap("site-a-acc-01", "192.0.2.15", [
                    ("site-a-dist-01", "Gi1/1/1", "Gi1/0/1"),
                ]),
                down_snap("site-b-core-01", "192.0.2.24"),
                down_snap("site-b-acc-01", "192.0.2.28"),
            ]
            merged = poller.apply_topology_cache(live, loaded)
            _nodes, edges, _meta = poller.build_topology(merged)
            self.assertEqual(edge_between(edges, "site-a-core-01", "site-b-core-01")["secondarystat"], "Down")
            self.assertEqual(edge_between(edges, "site-b-core-01", "site-b-acc-01")["secondarystat"], "Down")

    def test_run_poll_reload_keeps_cached_links(self) -> None:
        devices = [
            seed("site-a-core-01", "192.0.2.11"),
            seed("site-a-dist-01", "192.0.2.13"),
            seed("site-a-acc-01", "192.0.2.15"),
            seed("site-b-core-01", "192.0.2.24"),
            seed("site-b-acc-01", "192.0.2.28"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            options = {
                "source": "snmp",
                "output_dir": tmp,
                "cache_enabled": True,
                "cache_ttl_seconds": 0,
                "walk_lldp": False,
                "poll_concurrency": 1,
            }
            poller.STATE.output_dir = Path(tmp)
            backend = poller.BuiltinSnmpBackend()
            with patch.object(poller, "poll_snmp_devices", return_value=HEALTHY):
                first = poller.run_poll(devices, options, poller.SnmpCreds(), backend=backend)
            self.assertEqual(len(first["edges"]), 4)
            self.assertTrue((Path(tmp) / poller.CACHE_FILENAME).is_file())

            down_live = [
                snap("site-a-core-01", "192.0.2.11", [
                    ("site-a-dist-01", "Te1/0/1", "Te1/1/1"),
                ]),
                snap("site-a-dist-01", "192.0.2.13", [
                    ("site-a-core-01", "Te1/1/1", "Te1/0/1"),
                    ("site-a-acc-01", "Gi1/0/1", "Gi1/1/1"),
                ]),
                snap("site-a-acc-01", "192.0.2.15", [
                    ("site-a-dist-01", "Gi1/1/1", "Gi1/0/1"),
                ]),
                down_snap("site-b-core-01", "192.0.2.24"),
                down_snap("site-b-acc-01", "192.0.2.28"),
            ]
            # Simulate docker restart: empty in-memory state, cache only on disk.
            poller.STATE.payload = poller.graph_payload([], [], {"updated": None})
            with patch.object(poller, "poll_snmp_devices", return_value=down_live):
                second = poller.run_poll(devices, options, poller.SnmpCreds(), backend=backend)
            self.assertEqual(len(second["edges"]), 4)
            wan = edge_between(second["edges"], "site-a-core-01", "site-b-core-01")
            internal = edge_between(second["edges"], "site-b-core-01", "site-b-acc-01")
            self.assertEqual(wan["color"], poller.COLOR_DOWN)
            self.assertEqual(internal["color"], poller.COLOR_DOWN)
            nodes = {n["id"]: n for n in second["nodes"]}
            self.assertEqual(nodes["site-b-core-01"]["mainstat"], "Down")
            self.assertEqual(nodes["site-b-core-01"]["title"], "site-b-core-01")


class TopologyCacheRecoveryAndPruneTests(unittest.TestCase):
    def test_recovery_returns_healthy_edges_and_honors_topology_change(self) -> None:
        cache = healthy_cache()
        recovered = [
            snap("site-a-core-01", "192.0.2.11", [
                ("site-a-dist-01", "Te1/0/1", "Te1/1/1"),
                ("site-b-core-01", "Te1/0/24", "Te1/0/24"),
            ]),
            snap("site-a-dist-01", "192.0.2.13", [
                ("site-a-core-01", "Te1/1/1", "Te1/0/1"),
                ("site-a-acc-01", "Gi1/0/1", "Gi1/1/1"),
            ]),
            snap("site-a-acc-01", "192.0.2.15", [
                ("site-a-dist-01", "Gi1/1/1", "Gi1/0/1"),
            ]),
            # site-b-core-01 came back, but the access switch moved off it
            snap("site-b-core-01", "192.0.2.24", [
                ("site-a-core-01", "Te1/0/24", "Te1/0/24"),
            ]),
            snap("site-b-acc-01", "192.0.2.28", []),
        ]
        merged = poller.apply_topology_cache(recovered, cache)
        nodes, edges, _meta = poller.build_topology(merged)
        self.assertTrue(all(n["mainstat"] == "Up" for n in nodes))
        wan = edge_between(edges, "site-a-core-01", "site-b-core-01")
        self.assertEqual(wan["secondarystat"], "Up")
        self.assertEqual(wan["color"], poller.COLOR_UP)
        self.assertFalse(any({e["source"], e["target"]} == {"site-b-core-01", "site-b-acc-01"} for e in edges))

    def test_prune_removed_config_device(self) -> None:
        cache = healthy_cache()
        cache.prune(["site-a-core-01", "site-a-dist-01", "site-a-acc-01", "site-b-core-01"])
        self.assertNotIn("site-b-acc-01", cache.devices)
        live = [
            snap("site-a-core-01", "192.0.2.11", [
                ("site-a-dist-01", "Te1/0/1", "Te1/1/1"),
                ("site-b-core-01", "Te1/0/24", "Te1/0/24"),
            ]),
            snap("site-a-dist-01", "192.0.2.13", [
                ("site-a-core-01", "Te1/1/1", "Te1/0/1"),
                ("site-a-acc-01", "Gi1/0/1", "Gi1/1/1"),
            ]),
            snap("site-a-acc-01", "192.0.2.15", [
                ("site-a-dist-01", "Gi1/1/1", "Gi1/0/1"),
            ]),
            snap("site-b-core-01", "192.0.2.24", [
                ("site-a-core-01", "Te1/0/24", "Te1/0/24"),
            ]),
        ]
        merged = poller.apply_topology_cache(live, cache)
        nodes, edges, _meta = poller.build_topology(merged)
        ids = {n["id"] for n in nodes}
        self.assertNotIn("site-b-acc-01", ids)
        self.assertFalse(any("site-b-acc-01" in {e["source"], e["target"]} for e in edges))

    def test_ttl_expires_stale_cache_entries(self) -> None:
        cache = healthy_cache()
        live = [down_snap("site-b-core-01", "192.0.2.24"), down_snap("site-b-acc-01", "192.0.2.28")]
        merged = poller.apply_topology_cache(live, cache, ttl_seconds=10, now=1_700_000_000 + 11)
        _nodes, edges, _meta = poller.build_topology(merged)
        self.assertEqual(edges, [])

    def test_clear_cache_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = healthy_cache()
            path = cache.save(Path(tmp))
            self.assertTrue(path.is_file())
            poller.clear_topology_cache(tmp)
            self.assertFalse(path.is_file())
            self.assertEqual(poller.TopologyCache.load(Path(tmp)).devices, {})


if __name__ == "__main__":
    unittest.main()
