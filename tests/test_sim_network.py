#!/usr/bin/env python3
"""Unit and live end-to-end SNMP tests for the 25-device simulated network."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sim"))

import cdp_poller as poller
import sim_network as sim


class SimTopologySpecTests(unittest.TestCase):
    def test_device_and_link_counts(self) -> None:
        devices = sim.build_devices("172.30.200")
        self.assertEqual(len(devices), 25)
        sites = {d.site for d in devices.values()}
        self.assertEqual(sites, {"site-a", "site-b"})
        site_a = [d for d in devices.values() if d.site == "site-a"]
        site_b = [d for d in devices.values() if d.site == "site-b"]
        self.assertEqual(len(site_a), 13)
        self.assertEqual(len(site_b), 12)
        self.assertEqual(len(sim.LINK_SPECS), 39)

    def test_unique_ips_and_macs(self) -> None:
        devices = sim.build_devices("172.30.200")
        ips = [d.ip for d in devices.values()]
        macs = [d.chassis_mac for d in devices.values()]
        self.assertEqual(len(ips), len(set(ips)))
        self.assertEqual(len(macs), len(set(macs)))

    def test_symmetric_neighbors(self) -> None:
        devices = sim.build_devices("172.30.200")
        for dev in devices.values():
            for iface in dev.interfaces:
                if iface.spare:
                    continue  # unused port, no neighbour
                peer = devices[iface.peer_name]
                matching = [
                    pif for pif in peer.interfaces
                    if pif.peer_name == dev.name and pif.short_name == iface.peer_short_port
                ]
                self.assertEqual(len(matching), 1, f"asymmetric link {dev.name}:{iface.short_name} -> {peer.name}")
                self.assertEqual(matching[0].peer_short_port, iface.short_name)

    def test_counters_increase_over_time(self) -> None:
        devices = sim.build_devices("172.30.200")
        dev = devices["site-a-core-01"]
        t0 = time.monotonic()
        _, mib0 = sim.build_device_mib(dev, devices, now=t0)
        _, mib1 = sim.build_device_mib(dev, devices, now=t0 + 5.0)
        self.assertGreater(mib1[sim.oid_of("1.3.6.1.2.1.1.3.0")][1], mib0[sim.oid_of("1.3.6.1.2.1.1.3.0")][1])
        self.assertGreater(mib1[(1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 6, 1)][1], mib0[(1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 6, 1)][1])
        self.assertGreater(mib1[(1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 10, 1)][1], mib0[(1, 3, 6, 1, 2, 1, 31, 1, 1, 1, 10, 1)][1])


class ExtraConfigMergeTests(unittest.TestCase):
    def test_expand_env_default_syntax(self) -> None:
        old = os.environ.pop("SIM_SNMP_COMMUNITY", None)
        try:
            self.assertEqual(poller.expand_env("${SIM_SNMP_COMMUNITY:-public}"), "public")
            os.environ["SIM_SNMP_COMMUNITY"] = "sim-ro"
            self.assertEqual(poller.expand_env("${SIM_SNMP_COMMUNITY:-public}"), "sim-ro")
        finally:
            if old is None:
                os.environ.pop("SIM_SNMP_COMMUNITY", None)
            else:
                os.environ["SIM_SNMP_COMMUNITY"] = old

    def test_extra_devices_keep_separate_community(self) -> None:
        primary_cfg = {
            "defaults": {"snmp": {"version": "2c", "community": "lab-secret"}},
            "devices": [{"name": "lab-sw-01", "host": "192.0.2.79"}],
        }
        extra_cfg = {
            "defaults": {"snmp": {"version": "2c", "community": "public"}},
            "devices": [{"name": "site-a-core-01", "host": "172.30.200.11"}],
        }
        old_env = os.environ.get("SNMP_COMMUNITY")
        os.environ["SNMP_COMMUNITY"] = "lab-secret"
        try:
            devs, _, _ = poller.devices_from_config(primary_cfg)
            extra_devs, _, _ = poller.devices_from_config(extra_cfg, use_env_community_override=False)
            devs.extend(extra_devs)
        finally:
            if old_env is None:
                os.environ.pop("SNMP_COMMUNITY", None)
            else:
                os.environ["SNMP_COMMUNITY"] = old_env

        self.assertEqual(len(devs), 2)
        self.assertEqual(devs[0].creds.community, "lab-secret")
        self.assertEqual(devs[1].creds.community, "public")

    @unittest.skipIf(poller.yaml is None, "PyYAML not installed in this environment")
    def test_load_extra_devices_from_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            primary = tmp_p / "devices.yaml"
            extra = tmp_p / "devices.sim.yaml"
            primary.write_text(
                "defaults:\n"
                "  snmp:\n"
                "    version: 2c\n"
                "    community: lab-secret\n"
                "devices:\n"
                "  - name: lab-sw-01\n"
                "    host: 192.0.2.79\n",
                encoding="utf-8",
            )
            sim.write_devices_sim_yaml(sim.build_devices("172.30.200"), extra, port=161)
            cfg = poller.load_config(primary)
            devs, _, _ = poller.devices_from_config(cfg)
            devs.extend(poller.load_extra_devices([extra, tmp_p / "does-not-exist.yaml"]))
            self.assertEqual(len(devs), 26)
            self.assertEqual(devs[0].creds.community, "lab-secret")
            self.assertEqual(devs[1].creds.community, "public")


class LiveSimEndToEndTests(unittest.TestCase):
    """Run all 25 simulated SNMP v2c agents on 127.0.200.11-.35 and poll with cdp_poller."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.port = 16161
        cls.devices = sim.build_devices("127.0.200")
        cls.server = sim.SimServer(
            devices=cls.devices,
            port=cls.port,
            community="public",
            control_host="127.0.0.1",
            control_port=0,
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        # Wait until sockets are bound
        deadline = time.monotonic() + 5.0
        while len(cls.server.sockets) < 25 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(cls.server.sockets) == 25, "simulator failed to bind all 25 loopback sockets"

        cls.seed_devices = [
            poller.SeedDevice(
                name=d.name,
                host=f"{d.ip}:{cls.port}",
                creds=poller.SnmpCreds(version="2c", community="public", timeout=0.6, retries=0),
            )
            for d in cls.devices.values()
        ]
        cls.backend = poller.BuiltinSnmpBackend()
        cls.options = {"source": "snmp", "walk_lldp": True, "probe_unmanaged": False, "poll_concurrency": 8}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.stop_event.set()
        cls.thread.join(timeout=3.0)

    def setUp(self) -> None:
        self.server.set_state("all", True)

    def test_full_discovery_25_nodes_39_edges(self) -> None:
        payload = poller.run_poll(self.seed_devices, self.options, self.seed_devices[0].creds, self.backend)
        self.assertEqual(len(payload["nodes"]), 25)
        self.assertEqual(len(payload["edges"]), 39)
        self.assertTrue(all(n["mainstat"] == "Up" and n["color"] == poller.COLOR_UP for n in payload["nodes"]))
        self.assertTrue(all(e["secondarystat"] == "Up" and e["color"] == poller.COLOR_UP for e in payload["edges"]))
        # Every edge should have been discovered over both CDP and LLDP and deduped
        self.assertTrue(all("CDP" in e["detail__protocol"] and "LLDP" in e["detail__protocol"] for e in payload["edges"]))

    def test_single_device_outage_and_restore(self) -> None:
        self.server.set_state("site-a-dist-01", False)
        payload = poller.run_poll(self.seed_devices, self.options, self.seed_devices[0].creds, self.backend)
        nodes = {n["id"]: n for n in payload["nodes"]}
        self.assertEqual(len(nodes), 25)
        self.assertEqual(nodes["site-a-dist-01"]["mainstat"], "Down")
        self.assertEqual(nodes["site-a-dist-01"]["color"], poller.COLOR_DOWN)
        up_count = sum(1 for n in payload["nodes"] if n["mainstat"] == "Up")
        # The 7 neighbours of site-a-dist-01 see their facing port go down, so they turn Warning (yellow)
        warn = sorted(n["id"] for n in payload["nodes"] if n["mainstat"] == "Warning")
        self.assertEqual(
            warn,
            ["site-a-acc-01", "site-a-acc-02", "site-a-acc-03", "site-a-acc-04", "site-a-core-01", "site-a-core-02", "site-a-dist-02"],
        )
        self.assertTrue(all(n["color"] == poller.COLOR_WARN and not n["highlighted"] for n in payload["nodes"] if n["mainstat"] == "Warning"))
        self.assertEqual(up_count, 17)

        # All 7 links attached to site-a-dist-01 (2 core + 1 dist + 4 access) should be Down/red
        dist_edges = [e for e in payload["edges"] if "site-a-dist-01" in (e["source"], e["target"])]
        self.assertEqual(len(dist_edges), 7)
        self.assertTrue(all(e["secondarystat"] == "Down" and e["color"] == poller.COLOR_DOWN for e in dist_edges))

        # Restore
        self.server.set_state("site-a-dist-01", True)
        payload2 = poller.run_poll(self.seed_devices, self.options, self.seed_devices[0].creds, self.backend)
        self.assertTrue(all(n["mainstat"] == "Up" for n in payload2["nodes"]))
        self.assertTrue(all(e["secondarystat"] == "Up" for e in payload2["edges"]))

    def test_whole_site_outage_and_restore(self) -> None:
        # Discover the healthy tree first so last-known Site B edges can be retained.
        poller.run_poll(self.seed_devices, self.options, self.seed_devices[0].creds, self.backend)
        self.server.set_state("site-b", False)
        payload = poller.run_poll(self.seed_devices, self.options, self.seed_devices[0].creds, self.backend)
        nodes = {n["id"]: n for n in payload["nodes"]}
        self.assertEqual(len(nodes), 25)
        site_a_nodes = [n for nid, n in nodes.items() if nid.startswith("site-a-")]
        site_b_nodes = [n for nid, n in nodes.items() if nid.startswith("site-b-")]
        self.assertEqual(len(site_a_nodes), 13)
        self.assertEqual(len(site_b_nodes), 12)
        # Site A cores lose their WAN port to Site B, so they turn Warning; the rest of Site A stays Up
        for n in site_a_nodes:
            expected = "Warning" if n["id"] in ("site-a-core-01", "site-a-core-02") else "Up"
            self.assertEqual(n["mainstat"], expected, n["id"])
        self.assertTrue(all(n["mainstat"] == "Down" and n["color"] == poller.COLOR_DOWN for n in site_b_nodes))

        # Both WAN links from site-a cores to site-b cores should be Down/red
        wan_edges = [
            e for e in payload["edges"]
            if ("site-a-core" in e["source"] and "site-b-core" in e["target"])
            or ("site-b-core" in e["source"] and "site-a-core" in e["target"])
        ]
        self.assertEqual(len(wan_edges), 2)
        self.assertTrue(all(e["secondarystat"] == "Down" and e["color"] == poller.COLOR_DOWN for e in wan_edges))
        # Last-known Site B internal edges stay on the map and render Down/red
        site_b_edges = [
            e for e in payload["edges"]
            if e["source"].startswith("site-b-") and e["target"].startswith("site-b-")
        ]
        self.assertEqual(len(site_b_edges), 18)
        self.assertTrue(all(e["secondarystat"] == "Down" and e["color"] == poller.COLOR_DOWN for e in site_b_edges))
        self.assertEqual(len(payload["edges"]), 39)

        # Restore
        self.server.set_state("site-b", True)
        payload2 = poller.run_poll(self.seed_devices, self.options, self.seed_devices[0].creds, self.backend)
        self.assertEqual(len(payload2["edges"]), 39)
        self.assertTrue(all(n["mainstat"] == "Up" for n in payload2["nodes"]))
        self.assertTrue(all(e["secondarystat"] == "Up" for e in payload2["edges"]))


if __name__ == "__main__":
    unittest.main()
