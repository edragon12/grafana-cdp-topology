# CDP / LLDP topology map for Grafana

This kit draws a live map of how your network devices are cabled together, using the neighbor information the devices already share through CDP and LLDP. A small program called the **poller** asks each device for its neighbors and status over **read-only SNMP**, and **Grafana** draws the answer as a map that refreshes every couple of minutes. Everything runs on one Ubuntu VM with Docker; nothing is installed on the network devices.

## How it works

![Diagram: network devices answer SNMP requests from the poller container, which serves the map as JSON on port 8080. The Grafana container reads that JSON and shows the dashboard on port 3000. Optionally, kentik_label_sync.py reads the same JSON and writes topology labels to Kentik devices.](docs/images/architecture.svg)

![Diagram in three stages: each device's CDP/LLDP neighbor table, the poller merging both directions and CDP plus LLDP sightings into single links and marking unknown neighbors gray, and the resulting map drawn by Grafana.](docs/images/neighbor-tables-to-map.svg)

![Diagram of an example network: core-sw-01 at the top, dist-sw-01 and dist-sw-02 below it, access-sw-01 and access point ap-floor1-01 below dist-sw-01, with tier and parent labels. A second panel shows core-sw-01 down and the devices below it marked as possibly cut off, all sharing the label headend:core-sw-01.](docs/images/example-topology-headend-outage.svg)

The setup steps in order:

```mermaid
flowchart LR
    A["1-2<br/>Get the files"] --> B["3-5<br/>Install Docker"]
    B --> C["6-9<br/>Check SNMP"]
    C --> D["10-13<br/>Fill in config"]
    D --> E["14<br/>Start"]
    E --> F["15-18<br/>Check poller<br/>and Grafana"]
    F --> G["19-20<br/>Read the map"]
    G -.-> H["Optional<br/>Kentik labels"]
```

## Before you start

Check each item before step 1:

- [ ] An **Ubuntu VM** (or Ubuntu computer) where you can run `sudo` commands.
- [ ] The VM can reach the **management IP address** of each device you want to map.
- [ ] Each of those devices has **SNMP read access** turned on, and you know the **read-only community string** (SNMPv2c) or the SNMPv3 user and keys.
- [ ] CDP is enabled on Cisco devices, or LLDP is enabled on other vendors. Most devices have one of them on by default.
- [ ] You have the kit files: this repository, either cloned or downloaded as a zip.
- [ ] Optional: a web browser on the VM, or on a computer that can reach the VM, to open Grafana.
- [ ] Optional, only for the label step: a Kentik login email and API token.

The addresses in this guide, such as `192.0.2.10`, are documentation examples (RFC 5737). Replace them with your own device addresses.

---

## Step by step

### Get the files

1. **Put the kit on the VM and open its folder.**

   If you downloaded a zip, unpack it and enter the folder it creates:

   ```bash
   unzip grafana-cdp-topology.zip
   cd grafana-cdp-topology
   ```

   If you cloned the repository instead:

   ```bash
   git clone <repository-url>
   cd grafana-cdp-topology
   ```

   **You should see** the kit's files when you list the folder:

   ```bash
   ls
   ```

   The list includes `docker-compose.yml`, `devices.yaml.example`, `cdp_poller.py` and the `grafana` folder. If you don't see `docker-compose.yml`, you are in the wrong folder; see [Troubleshooting](#troubleshooting).

2. **Check that you stay in this folder.** Every command in this guide is run from the folder that contains `docker-compose.yml`. To confirm at any time:

   ```bash
   pwd
   ls docker-compose.yml
   ```

   **You should see** a path ending in `/grafana-cdp-topology`, then `docker-compose.yml`.

### Install Docker if needed

3. **Check whether Docker and Docker Compose are already installed.**

   ```bash
   docker --version
   docker compose version
   ```

   **You should see** a version line from each command, for example `Docker version ...` and `Docker Compose version v2...`. If both print a version, skip to step 6.

4. **Install Docker Engine and the Compose plugin** if step 3 said `command not found`.

   ```bash
   sudo apt-get update
   sudo apt-get install -y docker.io docker-compose-v2
   ```

   **You should see** the install finish without errors. If your Ubuntu release doesn't offer `docker-compose-v2`, install Docker Engine and the Compose plugin using Docker's own instructions for Ubuntu instead.

5. **Allow your user to run Docker without `sudo`** (optional, but the rest of this guide assumes it).

   ```bash
   sudo usermod -aG docker $USER
   ```

   Then log out and log back in, and run `docker compose version` again. **You should see** the version line without a permission error. If you skip this step, put `sudo` in front of every `docker` command below.

### Confirm the devices answer SNMP

Doing this before you start the kit saves time, because an empty map is almost always an SNMP problem.

6. **Install the SNMP command-line tools on the VM.**

   ```bash
   sudo apt-get install -y snmp
   ```

   **You should see** the install finish. `snmpget -V` then prints a version.

7. **Check that a device answers ping.**

   ```bash
   ping -c 3 192.0.2.10
   ```

   **You should see** lines ending in `3 received` (or similar). If ping fails, fix network reachability first. Some devices block ping but still answer SNMP, so if you know ping is blocked, continue anyway.

8. **Ask the device for its name over SNMP.** Type the community string when asked; it is not shown on screen.

   ```bash
   read -rsp "SNMP community: " SNMP_COMMUNITY; echo
   snmpget -v2c -c "$SNMP_COMMUNITY" 192.0.2.10 sysName.0
   ```

   **You should see** one line like:

   ```text
   iso.3.6.1.2.1.1.5.0 = STRING: "core-sw-01"
   ```

   If you see `Timeout: No Response`, the device isn't answering SNMP. See [Troubleshooting](#troubleshooting).

9. **Ask the device for its CDP neighbors.**

   ```bash
   snmpwalk -v2c -c "$SNMP_COMMUNITY" 192.0.2.10 1.3.6.1.4.1.9.9.23.1.2.1.1.6
   ```

   **You should see** one line per neighbor, each ending in the neighbor's name. If the device uses LLDP instead of CDP, try `snmpwalk -v2c -c "$SNMP_COMMUNITY" 192.0.2.10 1.0.8802.1.1.2.1.4.1.1.9`. Repeat steps 7 to 9 for each device you want to poll. Afterwards, clear the community from your shell with `unset SNMP_COMMUNITY`.

### Fill in the configuration

10. **Create your own copies of the two configuration files.** The copies are ignored by git, so your real settings aren't committed.

    ```bash
    cp devices.yaml.example devices.yaml
    cp .env.example .env
    ```

    **You should see** no output. `ls -a` now lists `devices.yaml` and `.env`.

11. **List the devices to poll in `devices.yaml`.**

    ```bash
    nano devices.yaml
    ```

    Find the `devices:` section near the bottom and replace the example entries with your devices, one `name` and `host` pair each:

    ```yaml
    devices:
      - name: core-sw-01
        host: 192.0.2.10
      - name: dist-sw-01
        host: 192.0.2.11
      - name: dist-sw-02
        host: 192.0.2.12
    ```

    Keep the line `community: ${SNMP_COMMUNITY}` under `defaults:` exactly as it is. It tells the poller to read the community from `.env`. Neighbors that you don't list still appear on the map, in gray. Save with Ctrl+O, Enter, then Ctrl+X.

    **You should see** your device list when you run `cat devices.yaml`.

12. **Put the SNMP community string in `.env`.**

    ```bash
    nano .env
    ```

    Change the line `SNMP_COMMUNITY=public` so it holds your read-only community string. If you use SNMPv3 instead, fill in `SNMP_V3_USER`, `SNMP_V3_AUTH_KEY` and `SNMP_V3_PRIV_KEY`, and set the SNMPv3 options on the device in `devices.yaml` as shown in the commented example there. Save and exit.

    **You should see** your setting with `grep SNMP_COMMUNITY .env`. Don't share this file.

13. **Change the Grafana admin password in `.env`** (recommended before anyone else can reach the VM).

    In `nano .env`, change `GRAFANA_ADMIN_PASSWORD=admin` to a password of your choice. The login name is `GRAFANA_ADMIN_USER`, `admin` by default.

    **You should see** the new value with `grep GRAFANA_ADMIN .env`.

### Start it

14. **Build and start the poller and Grafana.**

    ```bash
    docker compose up -d --build
    ```

    The first run downloads the Grafana image and builds the poller image, which can take a few minutes.

    **You should see** both containers running:

    ```bash
    docker compose ps
    ```

    The list shows `cdp-poller` and `cdp-grafana` with a state of `running` (Grafana may say `health: starting` for a short time).

    **Want to look around before setting up SNMP?** Create the config files as in step 10 and start with example data instead: `SAMPLE_DATA=true docker compose up -d --build`. The map then shows the bundled example network. Stop it with `docker compose down` before starting with real devices.

### Check the poller (port 8080) and Grafana (port 3000)

15. **Read the poller log.**

    ```bash
    docker compose logs poller
    ```

    **You should see** lines like these (names and numbers will be yours):

    ```text
    HTTP listening on http://0.0.0.0:8080 (graph.json, nodes.json, edges.json)
    SNMP polling core-sw-01 (192.0.2.10)
      192.0.2.10 sysName=core-sw-01 neighbors=2 interfaces=28
    Wrote 5 nodes, 4 edges in 1.8s (source=snmp)
    ```

    A line saying `unreachable` means that device didn't answer SNMP; see [Troubleshooting](#troubleshooting).

16. **Check the poller's web output on port 8080.**

    ```bash
    curl -s http://localhost:8080/health
    curl -s http://localhost:8080/graph.json
    ```

    **You should see** `"status": "ok"` from `/health`, and from `/graph.json` a block of JSON with `nodes` and `edges` lists. In `meta`, `reachable` should equal `seed_devices`.

17. **Open Grafana on port 3000.**

    In a browser on the VM, go to [http://localhost:3000](http://localhost:3000). From another computer, use `http://<VM-IP-address>:3000`.

    **You should see** the Grafana login page. Log in with the user and password from `.env` (`admin` / `admin` unless you changed them). Grafana may ask you to change the password.

18. **Open the dashboard.**

    Open the menu, choose **Dashboards**, open the **CDP Topology** folder, and click **CDP / LLDP Topology**. You can also go straight to [http://localhost:3000/d/cdp-l2-topology](http://localhost:3000/d/cdp-l2-topology).

    **You should see** the **Layer-2 topology (CDP / LLDP)** panel across the full width, drawn in Grafana's **Layered** layout (core toward the left, access and access points toward the right). **Device status** and **Links** sit side by side underneath, with Status cells colored green, yellow, or red. The dashboard refreshes every minute, and the poller re-polls every 120 seconds by default, so allow up to a few minutes after a change.

    ![Illustration of the Grafana dashboard, labeled as an illustration and not a real screenshot: breadcrumb Dashboards / CDP Topology / CDP / LLDP Topology, an About panel, the Layer-2 topology Node Graph, a Device status table, and a Links table.](docs/images/grafana-dashboard-illustration.svg)

### Read the map

19. **Learn the colors.**

    | Color | Node (device) | Line (link) |
    | --- | --- | --- |
    | Green | A device in `devices.yaml` that answered SNMP (dark center, green ring) | The link is up |
    | Yellow | A device in `devices.yaml` that answered SNMP, but has a port that is enabled and down, or a down link (Warning; dark center, yellow ring) | — |
    | Red | A device in `devices.yaml` that did not answer SNMP | A known port on the link is down, or either end of the link is unreachable |
    | Gray | A neighbor found through CDP/LLDP that is not in `devices.yaml` (not polled) | — |

    Each node shows its name, IP address, status (`Up`, `Warning`, `Down`, or `Unmanaged`) and role (`Core`, `Dist`, `Access`, `AP`, and so on). Larger circles are closer to the core. Each line is labeled with the ports at both ends, for example `Gi1/0/1 ↔ Gi0/1`, and runs from the higher tier toward the lower tier. Hover over a node or line to see extra details such as platform, neighbor count, and protocol (CDP, LLDP or both). A yellow Warning node also shows why it is yellow, for example `1 interface down: Gi1/0/48`. Ports that are shut on purpose do not cause a warning.

    If a polled device goes down, or an up neighbor stops listing it after CDP/LLDP hold time, the poller keeps the last-known links so the tree stays wired together. Those cached links are drawn red. The cache is saved in the poller's output folder (`/data` in Docker, so `docker restart cdp-poller` does not wipe it). Devices removed from `devices.yaml` are dropped from the cache on the next poll. Optional: set `TOPOLOGY_CACHE_TTL` to a number of seconds to expire unused cache entries, or start the poller with `--clear-cache` / `TOPOLOGY_CACHE_CLEAR=true` to wipe the cache.

20. **Use the tables.** **Device status** lists every node with its address, role and color-coded status. **Links** lists every connection with its ports and up/down state. The **Device** menu at the top is there for later Kentik filters.

### Optional: Kentik traffic panels

21. **Connect Kentik in Grafana** if you want traffic or device-health panels next to the map. In Grafana, go to **Connections → Add new connection**, open **Kentik**, choose the **Region**, enter your Kentik **email** and **API token**, and click **Save & test**. The plugin's query format isn't published, so add panels yourself in the query editor, or import the plugin's bundled dashboards from its **Dashboards** tab. Details are in [docs/REFERENCE.md](docs/REFERENCE.md#kentik-plugin--verified-vs-not).

---

## Optional: Kentik label sync

`kentik_label_sync.py` reads the map and adds labels to the matching devices in Kentik: `tier:core`, `tier:dist` or `tier:access` (hops from the head-end), `headend:<name>`, `parent:<name>` and optionally `site:<name>`. It only reads unless you add `--apply`. It uses Python 3 and needs no extra packages. The separate companion repo `kentik-servicenow-alert-correlation` uses these labels to group a ServiceNow alert storm under the head-end alert.

1. **Preview the labels without contacting Kentik.**

   ```bash
   python3 kentik_label_sync.py --headend core-sw-01 --offline
   ```

   It reads the live map from `http://127.0.0.1:8080/graph.json`, so the poller must be running. **You should see** `DRY RUN (no writes)`, the chosen head-end, and a table of nodes with hop, tier, parent and computed labels. Replace `core-sw-01` with your head-end, or leave out `--headend` to let the script choose one.

2. **Add your Kentik credentials to the shell** (not to a file in the kit).

   ```bash
   export KENTIK_EMAIL='you@example.com'
   read -rsp "Kentik API token: " KENTIK_API_TOKEN; echo; export KENTIK_API_TOKEN
   ```

3. **Do a dry run against Kentik.**

   ```bash
   python3 kentik_label_sync.py --headend core-sw-01
   ```

   **You should see** which Kentik device each node matched, and the exact label changes. Nothing is written. Add `--region eu` for an EU tenant. Check any unmatched nodes before continuing.

4. **Apply the labels** once the dry run looks right.

   ```bash
   python3 kentik_label_sync.py --headend core-sw-01 --apply
   ```

   **You should see** `APPLY (writes enabled)` and one `updated` line per changed device. Labels you added by hand are kept.

5. **Clear the credentials from the shell** when done.

   ```bash
   unset KENTIK_EMAIL KENTIK_API_TOKEN
   ```

More options, including `--replace-managed` and a timer, are in [docs/REFERENCE.md](docs/REFERENCE.md#auto-tagging-kentik-devices-parenttier-labels).

---

## Optional: 25-device simulated network

Want a larger demo map without adding more physical hardware? The kit includes an optional **25-device simulated network** (two sites, redundant core/distribution/access switches, access points, and dual WAN links) that answers real SNMP v2c with CDP, LLDP, and increasing interface counters. It is off by default and runs alongside your real `devices.yaml` without modifying your config.

- Start with simulated devices: `./sim/simctl.sh start`
- Fake a single-device or whole-site outage: `./sim/simctl.sh down site-a-dist-01` or `./sim/simctl.sh down site-b`
- Put a device or site into Warning (yellow, still reachable): `./sim/simctl.sh warn site-a-acc-02`
- Bring it back: `./sim/simctl.sh up site-a-dist-01` or `./sim/simctl.sh up site-b`
- Stop simulated devices (real lab only): `./sim/simctl.sh stop`

Full step-by-step guide and topology diagram: [docs/SIMULATED_NETWORK.md](docs/SIMULATED_NETWORK.md).

---

## Stop, update and uninstall

Run these from the kit folder.

- **Stop** the containers but keep Grafana's saved settings:

  ```bash
  docker compose down
  ```

- **Start again** later:

  ```bash
  docker compose up -d
  ```

- **Restart the poller** after editing `devices.yaml` or `.env`:

  ```bash
  docker compose up -d --force-recreate poller
  ```

- **Update** after changing the kit's files (for example `cdp_poller.py` or `Dockerfile`):

  ```bash
  docker compose up -d --build
  ```

- **Uninstall** the containers and Grafana's stored data (dashboards edited in the UI, password changes):

  ```bash
  docker compose down -v
  docker image rm grafana-cdp-topology-poller
  ```

  If the second command says the image name isn't found, run `docker images` to see the poller image name. Your `devices.yaml` and `.env` stay in the folder; delete the folder to remove them.

---

## Troubleshooting

**The device answers ping, but SNMP doesn't answer** (`Timeout: No Response`, or `unreachable` in the poller log)

- Check the community string, including upper and lower case, and that it is a read-only community.
- Check that SNMP is enabled on the device and that any SNMP access list allows the VM's IP address. From inside Docker, the device sees the VM's address, but a firewall on the VM can still block replies.
- Make sure UDP port 161 isn't blocked between the VM and the device.
- Check that `.env` holds the community and that `devices.yaml` still says `community: ${SNMP_COMMUNITY}`. Don't write `${public}` or paste the community into `devices.yaml`.
- Don't run the poller with `sudo` when running it outside Docker; `sudo` drops `SNMP_COMMUNITY`.
- After changing `.env`, recreate the poller: `docker compose up -d --force-recreate poller`.

**Neighbors are missing from the map**

- Check that CDP or LLDP is enabled on both ends of the link. LLDP walking is on by default (`walk_lldp: true`).
- Only devices listed in `devices.yaml` are asked for neighbors. A neighbor of a neighbor appears only if the device in between is also polled, or if it reports that neighbor itself.
- If the poller log shows a device as reachable with `neighbors=0`, run the CDP or LLDP walk from step 9 on that device.
- Wait for the next poll (120 seconds by default) and refresh the dashboard.

**A neighbor shows under a MAC address or a different name**

- Some devices announce a MAC address over CDP but a friendly name over LLDP. The poller merges the two when the CDP ID is a MAC and matches the LLDP chassis ID. If it can't match them, the MAC appears as its own gray node.
- A seed device is named on the map by its SNMP `sysName`. If neighbors call it by another name, and that name isn't its `sysName`, its configured `name`, its CDP device ID or its IP, it can appear twice. Setting the `name` in `devices.yaml` to the name neighbors use can help when the device has no `sysName`.
- Domain suffixes and serial numbers in brackets, such as `switch.example.net(FDO1234)`, are removed before matching.

**The Grafana map is empty**

- Check the poller first: `curl -s http://localhost:8080/graph.json` and `docker compose logs poller`. If the JSON has no nodes, fix SNMP as above.
- Check that both containers run: `docker compose ps`.
- Check that Grafana can reach the poller: `docker compose logs grafana`.
- If the dashboard shows "No data", check that the **Infinity** data source exists under **Connections → Data sources**. It is created automatically at startup.
- If you started with `SAMPLE_DATA=true`, the map shows example data, not your network.

**Port already in use** (`port is already allocated` or `address already in use`)

- Find what uses the port:

  ```bash
  sudo ss -ltnp | grep -E ':3000|:8080'
  ```

- If a poller is running directly on the VM, stop it before starting Docker.
- For Grafana, set another port in `.env`, for example `GF_SERVER_HTTP_PORT=3001`, then run `docker compose up -d` and open port 3001.
- The poller's host port 8080 is fixed in `docker-compose.yml`. Free port 8080 rather than changing it, so the checks in this guide still match.

**Commands fail after unzipping, or "no configuration file provided"**

- The zip unpacks into a `grafana-cdp-topology` folder, and sometimes that folder holds another folder with the same name. Run `ls`; if you see only `grafana-cdp-topology`, run `cd grafana-cdp-topology` again.
- `docker compose` must be run in the folder that contains `docker-compose.yml`. Check with `ls docker-compose.yml`.

**`devices.yaml` is missing**

- Docker Compose needs `devices.yaml` to exist. Create it with `cp devices.yaml.example devices.yaml` (step 10).

---

## What has been tested

- The kit has run on an Ubuntu VM with Docker Compose, polling lab devices and showing the map in Grafana.
- The unit tests (`python3 -m unittest discover -s tests`) cover SNMP output parsing, link de-duplication, CDP/LLDP merging, layered layout, Warning colors, last-known topology cache during outages, the 25-device simulator, and label sync.
- The Docker setup in this guide was **not** started while writing it, and the Ubuntu package names in steps 4 and 6 were not checked against a live Ubuntu VM. The screens in this guide are illustrations or example output, not screenshots.

---

## Glossary

| Term | Meaning |
| --- | --- |
| **SNMP** | Simple Network Management Protocol. A standard way to read information from network devices, usually on UDP port 161. |
| **Community string** | The shared password for SNMPv1/v2c. Use a read-only one. |
| **SNMPv3** | A newer SNMP version with a user name, authentication and encryption instead of a community string. |
| **CDP** | Cisco Discovery Protocol. Cisco devices announce themselves and learn directly connected neighbors. |
| **LLDP** | Link Layer Discovery Protocol. The vendor-neutral equivalent of CDP. |
| **Seed device** | A device listed in `devices.yaml` that the poller queries over SNMP. |
| **Unmanaged neighbor** | A device seen in a neighbor table but not listed in `devices.yaml`. Shown in gray. |
| **Poller** | `cdp_poller.py`, which collects neighbor data and serves the map as JSON on port 8080. |
| **Docker / container** | Docker runs programs in isolated containers. Compose starts the poller and Grafana containers together from `docker-compose.yml`. |
| **Grafana** | A web dashboard tool, here on port 3000. |
| **Infinity** | The Grafana data source plugin that reads the poller's JSON. |
| **Node Graph** | The Grafana panel that draws devices as circles and links as lines. |
| **Head-end** | The top device of a part of the network, such as the core switch. |
| **Tier** | How far a device is from the head-end: core (0 hops), dist (1 hop), access (2 or more). |

---

## More detail

- [docs/REFERENCE.md](docs/REFERENCE.md): how the poller works, the optional Kentik data source for the poller, Node Graph JSON, the Grafana Kentik plugin, limits, security notes, label sync details, tests and sources.
- [docs/SIMULATED_NETWORK.md](docs/SIMULATED_NETWORK.md): optional 25-device simulated SNMP network, outage and Warning demos, and how the layered map is laid out.
- [kentik-queries/README.md](kentik-queries/README.md): exporting Kentik query bodies for the optional Kentik poller source.
