# Optional: 25-device simulated network

Add 25 simulated switches, routers, and access points to your Grafana topology map alongside your real lab devices. Every simulated device answers **real SNMP v2c** (MIB-II system, IF-MIB with increasing traffic counters, Cisco CDP, and LLDP), so `cdp-poller` discovers them the exact same way it discovers real gear — no static JSON shortcuts.

This add-on is **off by default**. Your normal `docker compose up -d`, `devices.yaml`, and `.env` are never overwritten.

![Architecture and topology of the 25-device simulated network across Site A and Site B](images/simulated-network-topology.svg)

## Topology layout (25 devices, 39 links)

| Site | Tier | Devices | Default IPs |
| --- | --- | --- | --- |
| **Site A** (13) | Core / head-end | `site-a-core-01`, `site-a-core-02` | `172.30.200.11` – `.12` |
| | Distribution | `site-a-dist-01`, `site-a-dist-02` | `172.30.200.13` – `.14` |
| | Access | `site-a-acc-01` .. `site-a-acc-04` | `172.30.200.15` – `.18` |
| | Access points | `site-a-ap-01` .. `site-a-ap-05` | `172.30.200.19` – `.23` |
| **Site B** (12) | Core / head-end | `site-b-core-01`, `site-b-core-02` | `172.30.200.24` – `.25` |
| | Distribution | `site-b-dist-01`, `site-b-dist-02` | `172.30.200.26` – `.27` |
| | Access | `site-b-acc-01` .. `site-b-acc-04` | `172.30.200.28` – `.31` |
| | Access points | `site-b-ap-01` .. `site-b-ap-04` | `172.30.200.32` – `.35` |

- **Dual WAN:** `site-a-core-01 ↔ site-b-core-01` and `site-a-core-02 ↔ site-b-core-02` (10G).
- **Redundancy:** full core-to-distribution mesh and dual-homed access switches inside both sites.
- **Lightweight:** all 25 devices run inside a single Python container (`cdp-sim-net`, ~25 MB RAM, 128 MB cap) on an internal Docker subnet (`172.30.200.0/24`) that does not clash with typical lab LAN ranges or default Docker bridges.

![Preview of the 25 nodes and 39 CDP+LLDP links discovered from a live SNMP v2c poll](images/simulated-topology-preview.png)

---

## How the map is laid out

- **Layered layout, full width.** The dashboard opens the topology panel in Grafana's **Layered** layout and gives it the full width of the page. The **Device status** and **Links** tables sit side by side underneath.
- **Links point downstream.** Each link runs from the higher tier to the lower tier: core → dist → access → AP. Links between devices of the same tier run alphabetically, for example `site-a-core-01 → site-b-core-01`. The port label follows the same order, so the first port belongs to the device on the left.
- **Tier is read from the device name.** `core`, `headend` and `spine` count as Core. `dist`, `agg`, `router`, `edgerouter` and `rtr` count as Dist. `acc`, `access`, `switch` and `sw` count as Access. `ap`, `mr`, `wifi` and `wireless` count as AP. A name with none of these words is treated as Access.
- **Node labels.** Each node shows its name (`title`), its IP address once (`subtitle`, below the node), its status `Up` / `Down` / `Unmanaged` (`mainstat`, inside the circle), and its role inside the circle (`secondarystat`): `Core`, `Dist`, `Access`, `AP`, `Router`, `Switch`, or `Neighbor` for an unmanaged neighbor. The hover card keeps only extra details such as platform, neighbor count, and the error when a device is down.
- **Node size shows the tier.** Core nodes are largest (radius 42), then Dist (36), Access/Switch (32), and AP or unmanaged neighbors (28).
- **Outages are highlighted.** Down devices and Down links are marked `highlighted`. Grafana 12.4 fills highlighted nodes with red (`#a00`) and uses `color` for the outer ring. Warning nodes stay unhighlighted so they keep a dark center and a yellow ring.

If the panel still shows the old **Force** layout, open the panel menu, choose **Edit**, and set **Graph layout** to **Layered** in the panel options. Grafana keeps a dashboard that was saved from its UI instead of the provisioned file.

## Device colors: green, yellow, red

| Color | Meaning |
| --- | --- |
| Green (`Up`) | The device answered SNMP and all its enabled ports and links are up |
| Yellow (`Warning`) | The device answered SNMP, but at least one port that is enabled is down, or one of its links is down. Hover over the node to see the reason (`detail__warning`), for example `1 interface down: Gi1/0/48` |
| Red (`Down`) | The device did not answer SNMP |
| Gray (`Unmanaged`) | A neighbor seen through CDP/LLDP that is not in the seed list |

Ports that are shut on purpose (ifAdminStatus down) do not cause a warning, so unused ports on real switches do not turn devices yellow.

When a device goes down, its neighbors lose the port facing it. Those neighbors stay reachable, so they turn **yellow** on the next poll. For example, `./sim/simctl.sh down site-a-dist-01` turns `site-a-dist-01` red and its 7 neighbors yellow.

To put a device into Warning without taking it down, use `./sim/simctl.sh warn <device|site-a|site-b>`. The device keeps answering SNMP, and one unused port (`Gi1/0/48`, or `eth1` on access points) goes down. `./sim/simctl.sh up <target>` clears both Down and Warning.

## Step by step

Run these commands from your kit folder (for example `~/grafana-cdp-topology/grafana-cdp-topology`).

1. **Start the kit with the simulated network enabled.**

   ```bash
   sudo ./sim/simctl.sh start
   ```

   This recreates the poller and Grafana containers, so updated poller code and the new dashboard layout load right away. Afterwards, reload the Grafana page with Ctrl+Shift+R.

   **You should see** Docker build `cdp-sim-net` (takes ~15 seconds the first time) and start `cdp-sim-net`, `cdp-poller`, and `cdp-grafana`, followed by:
   `Simulated network started (25 devices on 172.30.200.11-.35).`

2. **Check the simulated device table.**

   ```bash
   ./sim/simctl.sh status
   ```

   **You should see** `Simulated devices: 25/25 UP, 0 DOWN` and all 25 devices listed as `UP`.

3. **Confirm the poller discovered all 25 simulated devices plus your real lab devices.**

   ```bash
   curl -s http://127.0.0.1:8080/health
   ```

   **You should see** `"nodes"` equal to **25 + your real lab device count** and `"edges"` equal to **39 + your real lab link count**. Open Grafana at [http://localhost:3000/d/cdp-l2-topology](http://localhost:3000/d/cdp-l2-topology) — every reachable device is **green** (`Up`).

4. **Simulate a single-device outage.**

   ```bash
   ./sim/simctl.sh down site-a-dist-01
   ```

   **You should see** JSON confirming `"action": "down", "target": "site-a-dist-01", "count": 1`.
   - `site-a-dist-01` immediately stops answering SNMP, and its 7 neighbors flip their facing ports to `ifOperStatus = down(2)`.
   - **How long until it shows on Grafana:** up to one poll cycle (`POLL_INTERVAL`, default **120 seconds**; set `POLL_INTERVAL=30` in `.env` for faster demos) plus ~4–8 seconds of polling, then click **Refresh** in Grafana (or wait for its 1-minute auto-refresh).
   - **What you should see on the map:** `site-a-dist-01` turns **red** (`Down`) and all 7 links connected to it turn **red** (`Down`). Its 7 neighbors (`site-a-core-01`, `site-a-core-02`, `site-a-dist-02`, `site-a-acc-01` .. `site-a-acc-04`) turn **yellow** (`Warning`), because their port facing `site-a-dist-01` went down. The other simulated devices and your real lab devices stay **green**.

5. **Bring the device back up.**

   ```bash
   ./sim/simctl.sh up site-a-dist-01
   ```

   **You should see** `"action": "up", "target": "site-a-dist-01", "count": 1`. On the next poll cycle, `site-a-dist-01`, its 7 links and its 7 neighbors return to **green**.

6. **Simulate a whole-site outage.**

   ```bash
   ./sim/simctl.sh down site-b
   ```

   **You should see** `"action": "down", "target": "site-b", "count": 12`.
   - **What you should see on the map after the next poll:** all 12 `site-b-*` nodes turn **red** (`Down`), both WAN links from `site-a-core-01` and `site-a-core-02` turn **red** (`Down`), `site-a-core-01` and `site-a-core-02` turn **yellow** (`Warning`) because their WAN ports went down, and the other 11 `site-a-*` nodes stay **green**.
   - *Honest note on internal Site B links:* because all 12 Site B devices stop answering SNMP during a whole-site outage, `cdp-poller` does not receive SNMP neighbor tables from inside Site B, so the 18 internal Site B links disappear until Site B comes back up (only the 2 WAN links reported by Site A remain visible as red). This matches how the poller behaves with real unreachable gear.

7. **Restore the whole site.**

   ```bash
   ./sim/simctl.sh up site-b
   ```

   **You should see** `"action": "up", "target": "site-b", "count": 12`. On the next poll, all 25 nodes and 39 links return to **green**. (You can also run `./sim/simctl.sh up all` at any time.)

8. **Stop the simulated network and return to your real lab only.**

   ```bash
   ./sim/simctl.sh stop
   ```

   **You should see** `Simulated network stopped. Poller is now running with your devices.yaml only.` Your `devices.yaml` and `.env` are untouched.

---

9. **Put a device into Warning (yellow).**

   ```bash
   ./sim/simctl.sh warn site-a-acc-02
   ./sim/simctl.sh status
   ```

   **You should see** `"action": "warn", "target": "site-a-acc-02", "count": 1`, then `Simulated devices: 24 UP, 1 WARN, 0 DOWN (of 25)`. On the next poll, `site-a-acc-02` turns **yellow** (`Warning`) and stays on the map with all its links **green**. Hover over it to see `1 interface down: Gi1/0/48`. Clear it with `./sim/simctl.sh up site-a-acc-02`.

## Customizing the subnet or SNMP community

If `172.30.200.0/24` clashes with a network on your VM, add one line to `.env` (using any unused `/24` prefix):

```bash
SIM_SUBNET_PREFIX=172.31.200
```

Optionally change the simulated SNMP community (defaults to `public`, completely separate from your real `SNMP_COMMUNITY`):

```bash
SIM_SNMP_COMMUNITY=sim-public
```

Then re-run `./sim/simctl.sh start`.

---

## Optional: adding simulated devices to Kentik

Because every simulated device serves standard MIB-II system info and increasing 32-bit/64-bit `ifTable`/`ifXTable` traffic counters over SNMP v2c, you *can* optionally add them to Kentik as SNMP devices (if your Kentik Universal Agent can reach the simulated subnet). **This is completely optional** — the Grafana topology map does not need Kentik for the simulated devices — and adding them to Kentik **may consume Kentik device licenses**.
