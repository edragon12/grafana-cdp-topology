#!/usr/bin/env python3
"""Tests for the Yellow (Warning) state: poller colors, simulator /warn, dashboard mappings."""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sim"))

import cdp_poller as poller  # noqa: E402
import sim_network as sim  # noqa: E402


def device(name: str, host: str, ifaces: dict[int, tuple[str, int, int | None]],
           neighbors: list[tuple[int, str, str, str]] | None = None, reachable: bool = True) -> poller.DeviceSnapshot:
    """ifaces: ifIndex -> (name, ifOperStatus, ifAdminStatus or None)."""
    return poller.DeviceSnapshot(
        seed_name=name,
        host=host,
        reachable=reachable,
        sys_name=name,
        interfaces={i: v[0] for i, v in ifaces.items()},
        oper_status={i: v[1] for i, v in ifaces.items()},
        admin_status={i: v[2] for i, v in ifaces.items() if v[2] is not None},
        neighbors=[poller.Neighbor("CDP", li, "", rid, rp, "", "") for li, rid, rp, _ in
                   [(a, b, c, d) for a, b, c, d in (neighbors or [])]],
        error="" if reachable else "SNMP timeout",
    )


class WarningStateTests(unittest.TestCase):
    def test_colors_constants(self) -> None:
        self.assertEqual(poller.COLOR_UP, "#73BF69")
        self.assertEqual(poller.COLOR_DOWN, "#F2495C")
        self.assertEqual(poller.COLOR_UNMANAGED, "#8E8E8E")
        self.assertEqual(poller.COLOR_WARN, "#FADE2A")

    def test_healthy_device_is_green(self) -> None:
        a = device("site-a-acc-01", "192.0.2.15", {1: ("Gi1/1/1", 1, 1), 2: ("Gi1/0/48", 1, 1)})
        nodes, _, _ = poller.build_topology([a])
        self.assertEqual(nodes[0]["mainstat"], "Up")
        self.assertEqual(nodes[0]["color"], poller.COLOR_UP)
        self.assertFalse(nodes[0]["highlighted"])
        self.assertNotIn("detail__warning", nodes[0])

    def test_enabled_but_down_port_is_warning(self) -> None:
        a = device("site-a-acc-01", "192.0.2.15", {1: ("Gi1/1/1", 1, 1), 2: ("Gi1/0/48", 2, 1)})
        nodes, _, _ = poller.build_topology([a])
        n = nodes[0]
        self.assertEqual(n["mainstat"], "Warning")
        self.assertEqual(n["mainStat"], "Warning")
        self.assertEqual(n["color"], poller.COLOR_WARN)
        # Grafana 12.4 fills highlighted nodes with #a00; Warning must stay unhighlighted
        # so the yellow color is the ring on a dark fill, not a red center.
        self.assertFalse(n["highlighted"])
        self.assertEqual(n["detail__warning"], "1 interface down: Gi1/0/48")

    def test_admin_down_unused_port_is_not_warning(self) -> None:
        a = device("site-a-acc-01", "192.0.2.15", {1: ("Gi1/1/1", 1, 1), 2: ("Gi1/0/47", 2, 2), 3: ("Gi1/0/46", 6, 1)})
        nodes, _, _ = poller.build_topology([a])
        self.assertEqual(nodes[0]["mainstat"], "Up")

    def test_down_link_makes_reachable_end_warning(self) -> None:
        core = device("site-a-core-01", "192.0.2.11", {1: ("Te1/0/3", 2, 1)}, [(1, "site-a-dist-01", "Te1/1/1", "")])
        dist = device("site-a-dist-01", "192.0.2.13", {}, reachable=False)
        nodes, edges, _ = poller.build_topology([core, dist])
        by = {n["id"]: n for n in nodes}
        self.assertEqual(edges[0]["secondarystat"], "Down")
        self.assertEqual(by["site-a-core-01"]["mainstat"], "Warning")
        self.assertEqual(by["site-a-core-01"]["color"], poller.COLOR_WARN)
        self.assertFalse(by["site-a-core-01"]["highlighted"])
        self.assertEqual(by["site-a-core-01"]["detail__warning"], "1 interface down: Te1/0/3; 1 link down")
        self.assertEqual(by["site-a-dist-01"]["mainstat"], "Down")
        self.assertEqual(by["site-a-dist-01"]["color"], poller.COLOR_DOWN)
        self.assertTrue(by["site-a-dist-01"]["highlighted"])

    def test_unreachable_device_stays_red(self) -> None:
        d = device("site-a-dist-01", "192.0.2.13", {1: ("Gi1/0/1", 2, 1)}, reachable=False)
        nodes, _, _ = poller.build_topology([d])
        self.assertEqual(nodes[0]["mainstat"], "Down")
        self.assertEqual(nodes[0]["color"], poller.COLOR_DOWN)


class SimWarnControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.port = 16165
        cls.devices = sim.build_devices("127.0.200")
        cls.server = sim.SimServer(devices=cls.devices, port=cls.port, community="public",
                                   control_host="127.0.0.1", control_port=18099)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        deadline = time.monotonic() + 5
        while len(cls.server.sockets) < 25 and time.monotonic() < deadline:
            time.sleep(0.05)
        cls.seeds = [poller.SeedDevice(name=d.name, host=f"{d.ip}:{cls.port}",
                                       creds=poller.SnmpCreds(version="2c", community="public", timeout=0.6, retries=0))
                     for d in cls.devices.values()]
        cls.backend = poller.BuiltinSnmpBackend()
        cls.options = {"source": "snmp", "walk_lldp": True, "poll_concurrency": 8}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop_event.set()

    def post(self, path: str) -> dict:
        req = urllib.request.Request("http://127.0.0.1:18099" + path, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())

    def status(self) -> dict:
        with urllib.request.urlopen("http://127.0.0.1:18099/status", timeout=5) as r:
            return json.loads(r.read())

    def poll(self) -> dict[str, dict]:
        payload = poller.run_poll(self.seeds, self.options, self.seeds[0].creds, self.backend)
        self.edges = payload["edges"]
        return {n["id"]: n for n in payload["nodes"]}

    def test_warn_then_up(self) -> None:
        self.post("/up/all")
        nodes = self.poll()
        self.assertEqual(len(nodes), 25)
        self.assertEqual(len(self.edges), 39)
        self.assertTrue(all(n["mainstat"] == "Up" for n in nodes.values()))

        res = self.post("/warn/site-a-acc-02")
        self.assertEqual(res["count"], 1)
        st = self.status()
        self.assertEqual((st["up"], st["warn"], st["down"]), (24, 1, 0))
        nodes = self.poll()
        n = nodes["site-a-acc-02"]
        self.assertEqual(n["mainstat"], "Warning")
        self.assertEqual(n["color"], poller.COLOR_WARN)
        self.assertFalse(n["highlighted"])
        self.assertEqual(n["detail__warning"], "1 interface down: Gi1/0/48")
        self.assertEqual(len(self.edges), 39)
        self.assertTrue(all(e["secondarystat"] == "Up" for e in self.edges))
        self.assertEqual(sum(1 for x in nodes.values() if x["mainstat"] == "Warning"), 1)

        self.post("/up/site-a-acc-02")
        nodes = self.poll()
        self.assertTrue(all(x["mainstat"] == "Up" for x in nodes.values()))

    def test_warn_site_and_peer_warning_on_down(self) -> None:
        self.post("/up/all")
        self.assertEqual(self.post("/warn/site-b")["count"], 12)
        nodes = self.poll()
        self.assertTrue(all(nodes[k]["mainstat"] == "Warning" for k in nodes if k.startswith("site-b-")))
        self.assertTrue(all(nodes[k]["mainstat"] == "Up" for k in nodes if k.startswith("site-a-")))
        self.post("/up/all")

        # Taking a device down makes its reachable neighbours Warning (their facing port goes down)
        self.post("/down/site-a-ap-03")
        nodes = self.poll()
        self.assertEqual(nodes["site-a-ap-03"]["mainstat"], "Down")
        self.assertEqual(nodes["site-a-acc-02"]["mainstat"], "Warning")
        self.assertIn("link down", nodes["site-a-acc-02"]["detail__warning"])
        self.post("/up/all")
        nodes = self.poll()
        self.assertTrue(all(x["mainstat"] == "Up" for x in nodes.values()))
        st = self.status()
        self.assertEqual((st["up"], st["warn"], st["down"]), (25, 0, 0))

    def test_warn_unknown_target_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/warn/no-such-device")
        self.assertEqual(ctx.exception.code, 404)


class DashboardMappingTests(unittest.TestCase):
    def test_status_columns_colored(self) -> None:
        dash = json.loads((ROOT / "grafana" / "dashboards" / "cdp-topology.json").read_text(encoding="utf-8"))
        by = {p["id"]: p for p in dash["panels"]}
        for pid in (3, 4):
            ov = [o for o in by[pid]["fieldConfig"]["overrides"] if o["matcher"]["options"] == "Status"]
            self.assertEqual(len(ov), 1, pid)
            props = {p["id"]: p["value"] for p in ov[0]["properties"]}
            self.assertEqual(props["custom.cellOptions"]["type"], "color-background")
            m = props["mappings"][0]["options"]
            self.assertEqual(m["Up"]["color"], "green")
            self.assertEqual(m["Warning"]["color"], "yellow")
            self.assertEqual(m["Down"]["color"], "red")
            self.assertIn("Unmanaged", m)
        self.assertIn("yellow = Warning", by[1]["options"]["content"])


if __name__ == "__main__":
    unittest.main()
