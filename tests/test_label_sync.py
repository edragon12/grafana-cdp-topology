#!/usr/bin/env python3
"""Unit tests for kentik_label_sync.py (stdlib only; Kentik is a local fake HTTP server)."""
from __future__ import annotations

import copy
import io
import json
import re
import sys
import threading
import unittest
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import kentik_label_sync as kls  # noqa: E402

SAMPLE = ROOT / "sample" / "graph.json"
FAKE_EMAIL = "lab-user@example.com"
FAKE_TOKEN = "fake-token-for-tests-only"


def sample_nodes():
    return kls.load_graph_file(str(SAMPLE))


def graph(nodes, edges):
    return kls.parse_graph({
        "nodes": [{"id": n, "title": n, "detail__ip": ip, "detail__role": role} for n, ip, role in nodes],
        "edges": [{"source": a, "target": b} for a, b in edges],
    })


# --------------------------------------------------------------------------- #
class SlugTests(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(kls.slugify("Core-SW-01.corp.local"), "core-sw-01")
        self.assertEqual(kls.slugify("switch(FDO1234)"), "switch")
        self.assertEqual(kls.slugify("Example DC / East"), "example-dc-east")
        self.assertEqual(kls.slugify("192.0.2.10"), "192.0.2.10")

    def test_managed_detection(self):
        for n in ("tier:core", "Headend:x", "parent:y", "site:lab"):
            self.assertTrue(kls.is_managed(n), n)
        for n in ("owner:netops", "tier", "prod", "role:core"):
            self.assertFalse(kls.is_managed(n), n)


class HierarchyTests(unittest.TestCase):
    def test_sample_graph_parsed(self):
        nodes = sample_nodes()
        self.assertEqual(len(nodes), 7)
        self.assertIn("192.0.2.10", nodes["core-sw-01"].ips)
        self.assertEqual(nodes["core-sw-01"].neighbors, {"edge-fw-01", "access-sw-01", "access-sw-02"})

    def test_auto_headend_picks_core(self):
        nodes = sample_nodes()
        hid, reason = kls.choose_headend(nodes)
        self.assertEqual(hid, "core-sw-01")
        self.assertIn("auto-selected", reason)

    def test_auto_bfs_tiers(self):
        nodes = sample_nodes()
        hid, _ = kls.choose_headend(nodes)
        p = kls.compute_hierarchy(nodes, hid, site="lab")
        self.assertEqual(p["core-sw-01"].labels, ["tier:core", "headend:core-sw-01", "site:lab"])
        self.assertEqual(p["access-sw-01"].labels,
                         ["tier:dist", "headend:core-sw-01", "parent:core-sw-01", "site:lab"])
        self.assertEqual(p["edge-fw-01"].hop, 1)
        self.assertEqual(p["ap-floor1-02"].labels,
                         ["tier:access", "headend:core-sw-01", "parent:access-sw-01", "site:lab"])
        self.assertEqual(p["wan-peer-01"].parent_id, "edge-fw-01")

    def test_explicit_headend_by_name_and_ip(self):
        nodes = sample_nodes()
        for ref in ("edge-fw-01", "EDGE-FW-01.lab.local", "192.0.2.1"):
            self.assertEqual(kls.find_node(nodes, ref), "edge-fw-01", ref)
        self.assertIsNone(kls.find_node(nodes, "does-not-exist"))
        p = kls.compute_hierarchy(nodes, "edge-fw-01")
        self.assertEqual(p["edge-fw-01"].labels, ["tier:core", "headend:edge-fw-01"])
        self.assertEqual(p["core-sw-01"].hop, 1)
        self.assertEqual(p["access-sw-02"].labels,
                         ["tier:access", "headend:edge-fw-01", "parent:core-sw-01"])
        self.assertEqual(p["ap-floor1-01"].hop, 3)
        self.assertEqual(p["ap-floor1-01"].labels[0], "tier:access")

    def test_headend_label_override(self):
        nodes = sample_nodes()
        p = kls.compute_hierarchy(nodes, "core-sw-01", headend_slug=kls.slugify("Example Core 01"))
        self.assertIn("headend:example-core-01", p["access-sw-01"].labels)

    def test_disconnected_node_gets_no_labels(self):
        nodes = graph([("core-1", "198.51.100.1", "seed"), ("acc-1", "198.51.100.2", "seed"),
                       ("island", "198.51.100.9", "seed")], [("core-1", "acc-1")])
        p = kls.compute_hierarchy(nodes, "core-1")
        self.assertIsNone(p["island"].hop)
        self.assertEqual(p["island"].labels, [])

    def test_auto_prefers_largest_component_seed(self):
        nodes = graph([("a", "198.51.100.1", "seed"), ("b", "198.51.100.2", "seed"), ("c", "198.51.100.3", "unmanaged"),
                       ("lonely-core", "198.51.100.4", "seed")],
                      [("a", "b"), ("b", "c")])
        hid, _ = kls.choose_headend(nodes)
        self.assertIn(hid, ("a", "b"))
        self.assertNotEqual(hid, "lonely-core")

    def test_chain_four_hops(self):
        nodes = graph([(f"n{i}", f"198.51.100.{i}", "seed") for i in range(4)],
                      [("n0", "n1"), ("n1", "n2"), ("n2", "n3")])
        p = kls.compute_hierarchy(nodes, "n0")
        self.assertEqual([p[f"n{i}"].labels[0] for i in range(4)],
                         ["tier:core", "tier:dist", "tier:access", "tier:access"])
        self.assertEqual(p["n3"].parent_id, "n2")


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.nodes = sample_nodes()

    def test_ip_match_across_fields(self):
        devices = [
            {"id": "1", "deviceName": "totally-different", "sendingIps": ["192.0.2.10"]},
            {"id": "2", "deviceName": "x2", "deviceSnmpIp": "192.0.2.11"},
            {"id": "3", "deviceName": "x3", "nms": {"agentId": "9", "ipAddress": "192.0.2.12"}},
        ]
        m = kls.match_devices(self.nodes, devices)
        self.assertEqual(m["core-sw-01"].device["id"], "1")
        self.assertTrue(m["core-sw-01"].how.startswith("ip"))
        self.assertEqual(m["access-sw-01"].device["id"], "2")
        self.assertEqual(m["access-sw-02"].device["id"], "3")

    def test_ip_wins_over_hostname(self):
        devices = [
            {"id": "1", "deviceName": "core-sw-01", "sendingIps": ["198.51.100.1"]},
            {"id": "2", "deviceName": "renamed", "sendingIps": ["192.0.2.10"]},
        ]
        m = kls.match_devices(self.nodes, devices)
        self.assertEqual(m["core-sw-01"].device["id"], "2")

    def test_hostname_fallback_strips_fqdn(self):
        devices = [
            {"id": "5", "deviceName": "CORE-SW-01.corp.local"},
            {"id": "6", "deviceName": "access-sw-01.lab"},
        ]
        m = kls.match_devices(self.nodes, devices)
        self.assertEqual(m["core-sw-01"].device["id"], "5")
        self.assertIn("hostname", m["core-sw-01"].how)
        self.assertEqual(m["access-sw-01"].device["id"], "6")

    def test_unmatched_nodes_reported(self):
        m = kls.match_devices(self.nodes, [{"id": "1", "deviceName": "core-sw-01"}])
        self.assertIsNotNone(m["core-sw-01"].device)
        self.assertIsNone(m["ap-floor1-01"].device)
        self.assertIn("unmanaged", m["ap-floor1-01"].note)
        self.assertIsNone(m["edge-fw-01"].device)
        self.assertEqual(m["edge-fw-01"].note, "not in Kentik")

    def test_ambiguous_and_double_claims(self):
        devices = [{"id": "1", "deviceName": "dup"}, {"id": "2", "deviceName": "dup.local"}]
        nodes = graph([("dup", "", "seed")], [])
        m = kls.match_devices(nodes, devices)
        self.assertIsNone(m["dup"].device)
        self.assertIn("ambiguous", m["dup"].note)

        nodes = graph([("sw-a", "198.51.100.1", "seed"), ("sw-b", "198.51.100.1", "seed")], [])
        m = kls.match_devices(nodes, [{"id": "7", "deviceName": "shared", "sendingIps": ["198.51.100.1"]}])
        self.assertIsNone(m["sw-a"].device)
        self.assertIsNone(m["sw-b"].device)
        self.assertIn("several nodes", m["sw-a"].note)


class MergeTests(unittest.TestCase):
    labels_by_id = {10: "owner:netops", 11: "env:lab", 20: "tier:dist", 21: "headend:old-core",
                    22: "tier:core", 23: "headend:core-sw-01", 24: "parent:core-sw-01"}

    def test_merge_keeps_existing_labels(self):
        dev = {"id": "1", "deviceName": "access-sw-01", "labels": [{"id": 10}, {"id": "11"}]}
        p = kls.plan_device("access-sw-01", dev, ["tier:dist", "headend:core-sw-01", "parent:core-sw-01"],
                            self.labels_by_id, replace_managed=False)
        self.assertEqual(p.add_names, ["tier:dist", "headend:core-sw-01", "parent:core-sw-01"])
        self.assertEqual(p.remove_names, [])
        self.assertEqual(p.final_ids, [10, 11, 20, 23, 24])
        self.assertEqual(p.final_new_names, [])

    def test_new_labels_flagged_for_creation(self):
        dev = {"id": "1", "deviceName": "x", "labels": [{"id": 10}]}
        p = kls.plan_device("x", dev, ["tier:access", "site:lab"], self.labels_by_id, False)
        self.assertEqual(p.final_new_names, ["tier:access", "site:lab"])
        self.assertEqual(p.final_ids, [10])

    def test_without_replace_stale_managed_kept(self):
        dev = {"id": "1", "deviceName": "x", "labels": [{"id": 10}, {"id": 21}]}
        p = kls.plan_device("x", dev, ["tier:core", "headend:core-sw-01"], self.labels_by_id, False)
        self.assertEqual(p.remove_names, [])
        self.assertIn(21, p.final_ids)

    def test_replace_managed_removes_only_stale_managed(self):
        dev = {"id": "1", "deviceName": "x", "labels": [{"id": 10}, {"id": 11}, {"id": 20}, {"id": 21}, {"id": 22}]}
        p = kls.plan_device("x", dev, ["tier:core", "headend:core-sw-01"], self.labels_by_id, True)
        self.assertEqual(sorted(p.remove_names), ["headend:old-core", "tier:dist"])
        self.assertEqual(p.final_ids, [10, 11, 22, 23])
        self.assertEqual(p.add_names, ["headend:core-sw-01"])

    def test_no_change_when_already_tagged(self):
        dev = {"id": "1", "deviceName": "x", "labels": [{"id": 10}, {"id": 22}, {"id": 23}]}
        p = kls.plan_device("x", dev, ["tier:core", "headend:core-sw-01"], self.labels_by_id, True)
        self.assertFalse(p.changed)


# --------------------------------------------------------------------------- #
# Fake Kentik v6 API
# --------------------------------------------------------------------------- #
class FakeKentik:
    def __init__(self):
        self.labels = [
            {"id": 10, "name": "owner:netops", "color": "#000000"},
            {"id": 11, "name": "env:lab", "color": "#000000"},
            {"id": 21, "name": "headend:old-core", "color": "#000000"},
            {"id": 20, "name": "tier:access", "color": "#000000"},
        ]
        self.devices = {
            "101": {"id": "101", "deviceName": "core-sw-01.lab.local", "sendingIps": ["192.0.2.10"],
                    "labels": [{"id": 10}]},
            "102": {"id": "102", "deviceName": "ACCESS-SW-01", "deviceSnmpIp": "192.0.2.11",
                    "labels": [{"id": 11}]},
            "103": {"id": "103", "deviceName": "access-sw-02", "nms": {"agentId": "1", "ipAddress": "192.0.2.12"},
                    "labels": [{"id": 20}, {"id": 21}, {"id": 10}]},
            "104": {"id": "104", "deviceName": "edge-fw-01.corp", "labels": []},
            "105": {"id": "105", "deviceName": "unrelated-fw", "sendingIps": ["203.0.113.5"], "labels": [{"id": 11}]},
        }
        self.requests = []   # (method, path)
        self.auth_ok = True
        self.next_label_id = 100
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                fake.requests.append((method, self.path, body,
                                      self.headers.get("X-CH-Auth-Email"), self.headers.get("X-CH-Auth-API-Token")))
                if (self.headers.get("X-CH-Auth-Email"), self.headers.get("X-CH-Auth-API-Token")) != (FAKE_EMAIL, FAKE_TOKEN):
                    return self._send(401, {"message": "unauthorized"})
                p = self.path
                if method == "GET" and p == "/device/v202504beta2/device":
                    return self._send(200, {"devices": list(fake.devices.values())})
                m = re.fullmatch(r"/device/v202504beta2/device/([^/]+)(/labels)?", p)
                if m:
                    dev = fake.devices.get(m.group(1))
                    if not dev:
                        return self._send(404, {"message": "not found"})
                    if method == "GET" and not m.group(2):
                        return self._send(200, {"device": copy.deepcopy(dev)})
                    if method == "PUT" and m.group(2):
                        dev["labels"] = [{"id": int(x["id"])} for x in body["labels"]]
                        return self._send(200, {"device": dev})
                if p == "/label/v202210/labels":
                    if method == "GET":
                        return self._send(200, {"labels": fake.labels})
                    if method == "POST":
                        lab = dict(body["label"])
                        lab["id"] = fake.next_label_id
                        fake.next_label_id += 1
                        fake.labels.append(lab)
                        return self._send(200, {"label": lab})
                return self._send(404, {"message": "no route"})

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PUT(self):
                self._handle("PUT")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def writes(self):
        return [(m, p) for m, p, *_ in self.requests if m != "GET"]

    def names(self, dev_id):
        by_id = {int(l["id"]): l["name"] for l in self.labels}
        return sorted(by_id[int(l["id"])] for l in self.devices[dev_id]["labels"])

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class KentikFlowTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeKentik()
        self.env = {"KENTIK_EMAIL": FAKE_EMAIL, "KENTIK_API_TOKEN": FAKE_TOKEN,
                    "KENTIK_API_BASE_URL": self.fake.url}

    def tearDown(self):
        self.fake.close()

    def run_sync(self, *args, env=None):
        buf = io.StringIO()
        rc = kls.run(["--sample", *args], out=buf.write_line if hasattr(buf, "write_line") else (lambda s: buf.write(s + "\n")),
                     env=self.env if env is None else env)
        return rc, buf.getvalue()

    def test_dry_run_is_default_and_writes_nothing(self):
        rc, text = self.run_sync()
        self.assertEqual(rc, 0)
        self.assertIn("DRY RUN", text)
        self.assertEqual(self.fake.writes(), [])
        self.assertIn("core-sw-01.lab.local (id 101, by ip 192.0.2.10)", text)
        self.assertIn("ACCESS-SW-01 (id 102, by ip 192.0.2.11)", text)
        self.assertIn("by ip 192.0.2.12", text)
        self.assertIn("by hostname edge-fw-01", text)
        self.assertIn("ap-floor1-01", text)
        self.assertIn("Kentik devices not in topology: unrelated-fw", text)
        self.assertIn("Labels to create", text)
        self.assertNotIn(FAKE_TOKEN, text)
        self.assertNotIn(FAKE_EMAIL, text)
        # auth headers were sent
        self.assertTrue(all(r[3] == FAKE_EMAIL and r[4] == FAKE_TOKEN for r in self.fake.requests))

    def test_apply_creates_and_merges(self):
        rc, text = self.run_sync("--site", "lab", "--apply")
        self.assertEqual(rc, 0, text)
        created = sorted(b["label"]["name"] for m, p, b, *_ in self.fake.requests if m == "POST")
        self.assertEqual(created, sorted(["tier:core", "tier:dist", "headend:core-sw-01",
                                          "parent:core-sw-01", "site:lab"]))  # APs are not Kentik devices here
        self.assertEqual(self.fake.names("101"), ["headend:core-sw-01", "owner:netops", "site:lab", "tier:core"])
        self.assertEqual(self.fake.names("102"),
                         ["env:lab", "headend:core-sw-01", "parent:core-sw-01", "site:lab", "tier:dist"])
        self.assertEqual(self.fake.names("104"), ["headend:core-sw-01", "parent:core-sw-01", "site:lab", "tier:dist"])
        # no --replace-managed: stale headend:old-core stays, tier:access stays
        self.assertIn("headend:old-core", self.fake.names("103"))
        self.assertIn("tier:access", self.fake.names("103"))
        self.assertIn("tier:dist", self.fake.names("103"))
        # untouched device
        self.assertEqual(self.fake.names("105"), ["env:lab"])
        self.assertNotIn(FAKE_TOKEN, text)
        # every device PUT was preceded by a GET of that device
        seq = [(m, p) for m, p, *_ in self.fake.requests]
        for i, (m, p) in enumerate(seq):
            if m == "PUT":
                dev = p.split("/")[-2]
                self.assertIn(("GET", f"/device/v202504beta2/device/{dev}"), seq[:i])

    def test_apply_is_idempotent(self):
        self.run_sync("--site", "lab", "--apply")
        before = copy.deepcopy(self.fake.devices)
        n_writes = len(self.fake.writes())
        rc, text = self.run_sync("--site", "lab", "--apply")
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake.devices, before)
        self.assertEqual(len(self.fake.writes()), n_writes)
        self.assertIn("0 device(s) updated", text)

    def test_replace_managed_apply(self):
        rc, text = self.run_sync("--apply", "--replace-managed")
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.fake.names("103"),
                         ["headend:core-sw-01", "owner:netops", "parent:core-sw-01", "tier:dist"])

    def test_fresh_read_preserves_label_added_after_listing(self):
        # Simulate someone adding a label between the list and the write: the fake GET returns current state,
        # so add a label to device 101 up front that is not in the plan's desired set.
        self.fake.labels.append({"id": 55, "name": "added:later", "color": "#000000"})
        self.fake.devices["101"]["labels"].append({"id": 55})
        rc, _ = self.run_sync("--apply")
        self.assertEqual(rc, 0)
        self.assertIn("added:later", self.fake.names("101"))

    def test_bad_credentials_reports_401_without_leaking(self):
        env = dict(self.env, KENTIK_API_TOKEN="wrong-token-value")
        with self.assertRaises(kls.SyncError) as cm:
            self.run_sync(env=env)
        self.assertIn("401", str(cm.exception))
        self.assertNotIn("wrong-token-value", str(cm.exception))
        self.assertEqual(self.fake.writes(), [])

    def test_apply_without_credentials_refused(self):
        with self.assertRaises(kls.SyncError):
            self.run_sync("--apply", env={})
        self.assertEqual(self.fake.requests, [])


class CliTests(unittest.TestCase):
    def test_conflicting_modes_rejected(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            kls.build_parser().parse_args(["--dry-run", "--apply"])
        self.assertEqual(cm.exception.code, 2)

    def test_defaults(self):
        a = kls.build_parser().parse_args([])
        self.assertFalse(a.apply)
        self.assertEqual(a.region, "us")
        self.assertEqual(kls.DEFAULT_GRAPH_URL, "http://127.0.0.1:8080/graph.json")
        self.assertEqual(kls.V6_HOSTS, {"us": "https://grpc.api.kentik.com", "eu": "https://grpc.api.kentik.eu"})

    def test_offline_sample_cli(self):
        buf = io.StringIO()
        rc = kls.run(["--sample", "--offline", "--json"], out=lambda s: buf.write(s + "\n"), env={})
        self.assertEqual(rc, 0)
        self.assertIn('"headend": "core-sw-01"', buf.getvalue())

    def test_graph_url_and_unknown_headend(self):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = SAMPLE.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/graph.json"
            buf = io.StringIO()
            rc = kls.run(["--graph-url", url, "--offline", "--headend", "edge-fw-01"],
                         out=lambda s: buf.write(s + "\n"), env={})
            self.assertEqual(rc, 0)
            self.assertIn("headend:edge-fw-01", buf.getvalue())
            with self.assertRaises(kls.SyncError):
                kls.run(["--graph-url", url, "--offline", "--headend", "nope"], out=lambda s: None, env={})
        finally:
            srv.shutdown()
            srv.server_close()

    def test_graph_file(self):
        buf = io.StringIO()
        rc = kls.run(["--graph-file", str(SAMPLE), "--offline"], out=lambda s: buf.write(s + "\n"), env={})
        self.assertEqual(rc, 0)
        self.assertIn("7 nodes", buf.getvalue())

    def test_unreachable_graph_url_message(self):
        with self.assertRaises(kls.SyncError) as cm:
            kls.run(["--graph-url", "http://127.0.0.1:9/graph.json", "--offline"], out=lambda s: None, env={})
        self.assertIn("graph.json", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
