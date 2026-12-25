# Reference: CDP / LLDP topology kit

Background and deep detail for the kit. For setup, start with the [README](../README.md).

Contents: demo talk track, what each file does, how the poller works, the optional Kentik data source for the poller, Node Graph JSON, the Grafana Kentik plugin, limits, security notes, label sync details, tests, and sources.

## Demo talk track

Kentik’s native maps don’t yet plot CDP-discovered links, so this Grafana view is a lightweight bridge for the POV: we walk CDP (and optionally LLDP) from our laptop, and Grafana’s Node Graph draws the real cabling with live up/down status. Traffic and NMS health still come from the official Kentik Grafana plugin on the same dashboard, so the story stays inside Kentik plus one small poller we host — not in the prospect’s environment. When Kentik maps add CDP, you can drop this and keep the same inventory.

---

## What you get

| Piece | Role |
| --- | --- |
| `cdp_poller.py` | Walks SNMP, dedupes bidirectional links, writes `nodes.json` / `edges.json` / `graph.json`, serves them on port 8080, and refreshes every 1–5 minutes |
| `grafana/dashboards/cdp-topology.json` | Node Graph + device and link tables via Infinity; a placeholder section for Kentik panels |
| `docker-compose.yml` | Grafana 12.4 (Infinity + Kentik plugins) and the poller, one command |
| `sample/` | Generic example JSON and a preview PNG labeled **example data** (not a live network) |
| `tests/test_poller.py` | Unit tests for MIB parsing, dedupe, colors, and JSON shape |
| `kentik_label_sync.py` | Tags Kentik devices with `tier:` / `headend:` / `parent:` / `site:` labels from `graph.json` (dry run by default) |
| Companion repo `kentik-servicenow-alert-correlation` (separate, not included here) | Uses the `headend:` / `tier:` / `parent:` / `site:` labels this kit writes to group a ServiceNow Event Management alert storm into one parent alert with child alerts |
| `tests/test_cdp_lldp_merge.py` | Unit tests for merging one device seen over both CDP (MAC ID) and LLDP (friendly name) |
| `tests/test_label_sync.py` | Unit tests for hierarchy, device matching, merge-safe labels, and dry-run vs apply against a fake Kentik API |
| `docker-compose.sim.yml` + `sim/` | Optional 25-device SNMP v2c simulator (off by default). Start with `./sim/simctl.sh start` |
| `tests/test_layout.py` | Layered layout: tier order, node labels, radius, and dashboard JSON |
| `tests/test_warning.py` | Yellow Warning state, admin-down ports, and simulator `/warn` |
| `tests/test_topology_cache.py` | Last-known edges during outages, poller reload, recovery, TTL, and config pruning |
| `tests/test_sim_network.py` | Simulator inventory, extra devices YAML merge, and live 25-node SNMP poll |

Node colors:

- **Green** — seed device is reachable by SNMP and its enabled ports and links are up, or a link is operationally up
- **Yellow** — seed device is reachable, but at least one admin-enabled port is down, or one of its links is down (Warning). Neighbors of a down device turn yellow on the next poll. Grafana draws this as a yellow ring on a dark fill.
- **Red** — seed device is unreachable, or a known interface is down
- **Gray** — neighbor learned from CDP or LLDP but not in the seed inventory (unmanaged)

The dashboard uses Grafana's **Layered** Node Graph layout. Links are oriented from core toward access so the tiers read left to right. See [SIMULATED_NETWORK.md](SIMULATED_NETWORK.md) for the optional simulator.

---

## How the poller works

On each cycle, for every seed device, the poller:

1. SNMP GET `sysName` (`10.20.0.3.10.0.1.5.0`), `sysDescr`, and `cdpGlobalDeviceId` when present.
2. Walks `ifName` (`10.20.0.3.10.20.0.1.1.1.1`, ifXTable), falls back to `ifDescr`, walks `ifOperStatus` (`10.20.0.3.10.20.0.1.1.8`: 1=up, 2=down, 3=testing, 4=unknown, 5=dormant, 6=notPresent, 7=lowerLayerDown), and walks `ifAdminStatus` (`10.20.0.3.10.20.0.1.1.7`) so ports that are shut on purpose do not put a reachable device into Warning.
3. Walks CDP cache columns: `cdpCacheAddress` / `AddressType`, `cdpCacheDeviceId`, `cdpCacheDevicePort`, `cdpCachePlatform`. The table is indexed by `cdpCacheIfIndex`, `cdpCacheDeviceIndex`. Address type `ip(1)` is a 4-byte IPv4 OCTET STRING.
4. Optionally walks LLDP `lldpRemTable` (`lldpRemSysName`, `lldpRemPortId`, `lldpRemPortDesc`, `lldpRemChassisId`, `lldpRemSysDesc`) and maps the local port through `lldpLocPortTable`. Useful for non-Cisco neighbors.
5. Dedupes A→B and B→A, and CDP+LLDP sightings of the same ports (Cisco long and short names such as `GigabitEthernet1/0/1` and `Gi1/0/1` are treated as the same).
   Some devices advertise different IDs over CDP and LLDP. For example, an access point may show its MAC (no separators) as the CDP device ID but a friendly name as the LLDP system name, with different remote port names (`Port 0` vs `eth0`). For each seed, the poller keeps the LLDP chassis ID and treats the two sightings as one device when the CDP ID is a MAC and equals the LLDP chassis ID (or the LLDP port ID, when that is a MAC). The node takes the LLDP system name and keeps the CDP IP and platform, and the link becomes one edge with protocol `CDP,LLDP`. Only if the LLDP chassis ID is missing or not a MAC does it fall back to: same local port (case-insensitive, so `fa1` = `fastethernet1`) and matching platform/description, and only when exactly one candidate matches. Neighbours with different chassis MACs are never merged, even on the same local port (for example two devices reached through an unmanaged switch).
6. Merges last-known CDP/LLDP neighbours from `topology_cache.json` in the output directory when a seed is unreachable or an up device has dropped a down neighbour. Cached links whose endpoint is down are drawn red. The cache is pruned when a device is removed from the seed list. Optional TTL: `TOPOLOGY_CACHE_TTL` or `defaults.poll.cache_ttl_seconds` (0 = keep until removed). Clear with `--clear-cache` or `TOPOLOGY_CACHE_CLEAR=true`.
7. Writes Node Graph JSON and serves `GET /graph.json`, `/nodes.json`, `/edges.json`, and `/health`. Default interval is 120 seconds (set `POLL_INTERVAL` or `defaults.poll.interval_seconds`).

SNMP access uses the **net-snmp** CLI (`snmpget` / `snmpwalk`) when it is on `PATH` (the Docker image includes it). If it is not, the poller falls back to **pysnmp** when that package is installed.

Without Docker, run a loop plus HTTP:

```bash
pip install -r requirements.txt    # PyYAML; also install net-snmp (Debian: snmp)
cp devices.yaml.example devices.yaml
export SNMP_COMMUNITY=your_read_only_community
python3 cdp_poller.py --config devices.yaml --output-dir ./data
```

- Use `--output-dir ./data` (a folder you can write to). Without it the poller uses the `output_dir` from `devices.yaml`, which is `/data` for the Docker image, and creating `/data` on the host needs root.
- Do **not** run the poller with `sudo`. `sudo` drops environment variables such as `SNMP_COMMUNITY`, so the community placeholder is never filled in and the polls fail.
- If the host poller is still running when you start Docker, port 8080 is already taken and the container cannot bind it. Stop the host poller first, then run `docker compose down` and `docker compose up -d`.

Or poll once (for a systemd timer) and serve the `data/` directory with any static file server. Unit files are in `systemd/`.


---

## Can the poller get this from Kentik?

Short answer: **device up/down and interface oper status, yes, through a documented Metrics Explorer API workflow. CDP/LLDP links, only in part, and not through a topology API.** SNMP remains the default, and is still the fallback for neighbor discovery.

### (a) CDP / LLDP neighbor links — unclear / partial

Kentik clearly *collects* Layer-2 adjacency. The portal NMS device **Connections** table shows automatically discovered links (documented as LLDP) and **manual** connections. Kentik also polls a set of **LLDP OIDs every three hours** and uses them to build an L2 topology map. There is **no documented public Topology, Connections, or manual-L2-override API** in the v6 catalog or in [api-schema-public](https://github.com/kentik/api-schema-public) (no topology service; the NMS package is only a metrics schema catalog).

What *is* documented as queryable NMS measurements ([NMS Policy Settings](https://kb.kentik.com/docs/nms-policy-settings)):

- `/lldp/global`
- `/lldp/interfaces`
- `/lldp/interfaces/neighbors`

If you export a Metrics Explorer query for `/lldp/interfaces/neighbors` (see below), the poller can use those rows as LLDP edges (`source: both` or `source: kentik`). Dimension slugs for remote sysName / port are not fully published; the poller recognizes several common names and you can set `defaults.kentik.field_map`.

**CDP:** AI Advisor’s internal NMS tool listed a measurement `/protocols/cdp/neighbors`. That path **does not appear in public Kentik docs** (AI Advisor later confirmed it could not find it in the public metric lists). Treat it as **unverified**. If it shows up in *your* Metrics Explorer picker, you can export it to `kentik-queries/cdp-neighbors.json`. Otherwise keep using SNMP for CDP.

Manual L2 overrides are portal-only unless Kentik Support documents an API.

### (b) Device up/down — yes (documented measurement + Query API workflow)

Kentik NMS derives Up/Down from SNMP reachability and publishes it on the `/system` measurement as the `online` metric (`available` is the reachability timeline). Source: [How Does Kentik Determine Device Up/Down Status?](https://kb.kentik.com/docs/how-does-kentik-determine-device-up-down-status).

You query it the same way as any Metrics Explorer view: **Actions → Show API Call → For Data / JSON Input**, then POST that body with the **Query Data method** of the [V5 Query API](https://kb.kentik.com/docs/query-api). [NMS Overview, “Using NMS via API”](https://kb.kentik.com/docs/nms-overview) and [Metrics Explorer](https://kb.kentik.com/docs/metrics-explorer) both say this is how NMS tables are retrieved via API.

Auth (documented): headers `X-CH-Auth-Email` and `X-CH-Auth-API-Token`. Token from **User Profile → Authentication**.

Default URL used by this kit: `POST https://api.kentik.com/api/v5/query/topXdata` (EU: `https://api.kentik.eu/api/v5/query/topXdata`). The same Query API article also prints `https://api.kentik.com/api/next/v5/query/topXdata`. **Use the exact URL from your Show API Call cURL** if it differs (`KENTIK_QUERY_URL`).

**Caveats:** the request body is not published as a static schema — you must paste the JSON from the portal. The V5 Query API is listed under “V5 APIs (Deprecated)”. Confirm long-term support with Kentik if you will poll this in production.

### (c) Interface operational status — yes (same workflow)

[NMS Interfaces](https://kb.kentik.com/docs/nms-interfaces) documents Oper status (Up, Down, Not Present, Lower Layer Down). [Metrics Explorer](https://kb.kentik.com/docs/metrics-explorer) and [NMS Policy Settings](https://kb.kentik.com/docs/nms-policy-settings) name the measurement `/interfaces/counters`. The UI label is “Oper status”; kebab-case `oper-status` is what Kentik’s own NMS Overview response examples use for metrics in that family (for example `in-utilization`). The poller accepts several name variants.

Query it with the same Show API Call → Query Data method as (b).

The v6 [Device APIs](https://kb.kentik.com/docs/device-apis) and [Interface APIs](https://kb.kentik.com/docs/interface-apis) (the latter is alpha) are **configuration** APIs. They are not documented as returning live `online` or `ifOperStatus`.

### Optional Kentik mode in this kit

Default is still **SNMP**. To use Kentik for (b)/(c) and, if you export them, LLDP/CDP neighbors:

1. Set `KENTIK_EMAIL` and `KENTIK_TOKEN` (and `KENTIK_REGION`).
2. In Metrics Explorer, run `/system` (`online`) and `/interfaces/counters` (Oper status), plus `/lldp/interfaces/neighbors` if you want links from Kentik. Copy **Show API Call → JSON Input** into `kentik-queries/system.json`, `interfaces.json`, and `lldp-neighbors.json` (see `kentik-queries/README.md`). Do not invent the body.
3. Set `POLL_SOURCE=both` (or `defaults.poll.source: both` / `defaults.kentik.source: both`). `snmp_fallback: true` (default) walks CDP/LLDP via SNMP when Kentik returns no neighbor rows.
4. `python3 cdp_poller.py --list-kentik-schema` calls the public catalog `GET /nms/v202505/metrics_schema` ([schema in api-schema-public](https://github.com/kentik/api-schema-public/blob/master/proto/kentik/nms/v202505/metrics_schema.proto); host `grpc.api.kentik.com`). That lists measurement names only; it is not a data query. Use it to see whether a CDP measurement exists in the tenant.

The Device/Interface inventory APIs and the Grafana Kentik plugin v3 NMS measurements are **not** used as a topology source here. Plugin v3 can query NMS in Grafana, but its on-disk query JSON is unpublished, and it is not a substitute for the poller’s Node Graph.

---

## Node Graph JSON

The poller emits the field names documented by Grafana’s Node Graph panel, and also the camelCase names used in Infinity’s Node Graph docs.

**Nodes:** `id` (required), `title`, `subtitle` / `subTitle`, `mainstat` / `mainStat`, `secondarystat` / `secondaryStat`, `color`, `highlighted`, plus `detail__*` tooltips.

Grafana 12.4 Node Graph draws `color` as the outer ring. Unhighlighted nodes keep a dark fill (readable text in dark mode). `highlighted: true` fills the circle with hardcoded red (`#a00`). Down nodes are highlighted. Warning nodes use yellow `color` (`#FADE2A`) and `highlighted: false` so they read as yellow/amber, not red-centered.

**Edges:** `id`, `source`, `target` (required), `mainstat` / `mainStat` (local ↔ remote ports), `secondarystat` / `secondaryStat` (`Up` / `Down`), `color`, `thickness`, plus `detail__*`.

Infinity is provisioned to query `http://poller:8080/graph.json` twice: format `node-graph-nodes` with root `nodes`, and `node-graph-edges` with root `edges`.

---

## Kentik plugin — verified vs not

Plugin id: **`kentik-connect-datasource`**. Current catalog version when this kit was written: **3.0.1**. Minimum Grafana version: **11.6**. This compose file pins **Grafana 12.4.0**, which is one of the versions the v3.0 announcement says was tested (11.6, 12.4, 13.0). Infinity 4.1.8 requires Grafana 11.6.11 or a later 12.x patch.

**Verified**

- Install from **Connections → Add new connection**, search for Kentik, or with `grafana cli plugins install kentik-connect-datasource`. This compose file uses `GF_PLUGINS_PREINSTALL` (and `GF_INSTALL_PLUGINS` as a fallback) with `kentik-connect-datasource` and `yesoreyeram-infinity-datasource`.
- Configure **Region** (US, EU, or Custom), **email**, and **API token**, then **Save & test**.
- API token comes from the Kentik portal: **User Profile → Authentication → Copy API Token**. API requests use headers `X-CH-Auth-Email` and `X-CH-Auth-API-Token`.
- The Grafana server must be able to reach Kentik. The v3.0 announcement says to allow `grpc.api.kentik.com` (US) or `grpc.api.kentik.eu` (EU).
- **Flow / traffic** queries are supported (bits/s, dimensions, Top N, site and device filters). That is consistent across the Kentik KB article *Grafana* (updated 2026-06-09) and the plugin listing.
- **v3.0** rebuilt the plugin as a backend data source. The official v3.0 product update and the Grafana catalog listing for 3.0.1 both say **NMS / SNMP device and interface metrics** can be queried, and that v3 ships a bundled **Kentik: NMS Device Health** dashboard (reachability, RTT, loss, CPU, memory, interface counters, and a live device filter). v3 also lists a measurement picker with families such as Traffic, NMS, and NMS Interfaces, plus time series, table, and node-graph response formats.
- **Events are not available in v3.0:** syslog, SNMP traps, and other `/events` measurements cannot be queried through the new API today (stated in the v3.0 announcement).
- Template variables can drive measurement, metrics, dimensions, and filter values in v3.0 (stated in that announcement). The older v2 query-editor docs also describe site and device template variables.

**Not verified — do not treat as a shipped query**

- The **exact v3 panel query JSON** (measurement identifiers, metric names, dimension keys, and the on-disk dashboard model) is **not published**. This kit therefore **does not** include pre-built Kentik Time series panels. Add them in the query editor after Save & test, or import the bundled dashboards from the data source **Dashboards** tab.
- **Provisioning keys** for the Kentik data source (`jsonData.email`, `jsonData.region`, `secureJsonData.token`) are a reasonable guess from the UI fields, **not** from official provisioning docs. An example file is at `grafana/provisioning/datasources/kentik.yml.example`. If Save & test fails, configure the data source in the UI.
- The Kentik KB article *Grafana* and *Dashboards & Querying* (both updated **2026-06-09**, before v3.0) still describe the plugin as focused on **flow data and dimensions**. That is older than v3.0.1. If a tenant is still on plugin v2.x, assume flow-only unless you confirm NMS in the query editor.
- The Grafana Labs catalog page for this plugin showed a banner that “the commercial agreement for this plugin has expired.” Confirm that the signed catalog install still works in the Grafana version you demo; the v3.0 announcement still tells you to install from the catalog.
- The catalog “Requirements” blurb still mentions Grafana v10.4, which conflicts with the stated dependency **Grafana >= 11.6.0**. Use 11.6 or later.
- “View Dashboard” style **drill-down from a Node Graph node into a Kentik query filtered by that device** is not documented as automatic. Use a dashboard variable or a manual filter.
- `$metric_group` in Alias By is documented with an example of `SNMP Device CPU (%)` in the v2 release notes; treat specific metric display names as examples, not a guaranteed list.

---

## Limits

- This is **not** a replacement for Kentik maps, Path, or NMS discovery. It is a POV bridge for CDP cabling.
- Refresh is every 1–5 minutes, not streaming. CDP/LLDP tables are only as current as the devices’ own caches.
- Unmanaged neighbors stay gray even if you later ping them. Add a device to `devices.yaml` if you want it polled and colored green or red.
- Two neighbors on the same switch port usually mean an intermediate device that does not speak CDP/LLDP toward the seed (or is not in inventory). The map will still draw two links to that port.
- On some vendors, LLDP’s `lldpRemLocalPortNum` is not `ifIndex`. The poller uses `lldpLocPortTable` when it can; if that table is missing, the local port label may be wrong.
- Port-name normalization covers common Cisco short/long forms. Unusual names may produce a duplicate edge until you add an alias.
- The `$device` dashboard variable is a convenience for later Kentik filters. Confirm it populates in your Grafana version; adjust the Infinity variable query if it does not.
- The bundled `sample/` files and `topology_preview.png` are **generic example data**, not a customer or lab network.

![Example topology — generic lab data, not a live network](../sample/topology_preview.png)

---

## Security notes

- SNMP access is **read-only**. Use a dedicated read-only community or SNMPv3 user. Do not reuse a write community.
- Put communities and v3 keys in **`.env` or `devices.yaml`**, never in the source, the dashboard JSON, or a slide. `devices.yaml` and `.env` are gitignored.
- The poller’s HTTP API has no authentication and is meant for the SE laptop or a lab VM on a trusted network. Do not expose port 8080 to the prospect’s users or the internet. Grafana should reach it on the compose network (`http://poller:8080`).
- Change `GRAFANA_ADMIN_PASSWORD` before any shared demo. Sign-up is disabled in compose.
- Do not store prospect credentials in this kit after the engagement. Delete `.env` and `devices.yaml` from the laptop when you are done.
- The Grafana server holds the Kentik API token. Treat that token like a password.

---

## Auto-Tagging Kentik Devices (Parent/Tier Labels)

`kentik_label_sync.py` reads the CDP/LLDP map (`graph.json`) and writes topology labels onto the matching Kentik devices:

| Label | Meaning |
| --- | --- |
| `tier:core` | the head-end (hop 0) |
| `tier:dist` | one hop from the head-end |
| `tier:access` | two or more hops away |
| `headend:<name>` | the head-end this device hangs off |
| `parent:<name>` | the upstream neighbour one hop closer to the head-end |
| `site:<name>` | optional, from `--site` |

These labels ride along with Kentik alerts, so ServiceNow Event Management can group a storm by `headend:` / `site:` and make the `tier:core` alert the parent. The separate companion repo `kentik-servicenow-alert-correlation` (not included here) uses these labels to do that grouping.

The script uses only the Python 3 standard library and the newest Kentik v6 APIs: Device `v202504beta2` (`GET /device/v202504beta2/device`, `PUT /device/v202504beta2/device/{id}/labels`) and Label `v202210` (`GET`/`POST /label/v202210/labels`) on `https://grpc.api.kentik.com` (US) or `https://grpc.api.kentik.eu` (EU). It is **dry run by default**: nothing is written unless you pass `--apply`. When it writes, it reads each device's current labels first and merges, so labels you added by hand are never removed. `--replace-managed` additionally removes stale `tier:` / `headend:` / `parent:` / `site:` labels after a topology change, and still keeps every other label.

**On the Universal Agent VM** (the CDP poller is serving `http://127.0.0.1:8080/graph.json`):

```bash
cd /opt/grafana-cdp-topology          # wherever the kit lives
export KENTIK_EMAIL='you@example.com'
read -rs KENTIK_API_TOKEN && export KENTIK_API_TOKEN   # paste token, not echoed; never put it in a file in the kit

# 1) Dry run: shows nodes, hops, tiers, parents, Kentik matches, and the exact label changes
python3 kentik_label_sync.py --headend core-sw-01 --site lab

# 2) Apply: creates missing labels and merges them onto the matched devices
python3 kentik_label_sync.py --headend core-sw-01 --site lab --apply
```

Useful options:

- `--headend <name-or-ip>` sets the head-end. Without it, the script picks one (largest connected group, seed device, core/head-end-like name, most links) and prints which node it picked and why.
- `--headend-label <value>` sets the value in `headend:<value>` if you want a name different from the node's hostname.
- `--graph-file data/graph.json` reads a saved graph; `--sample` uses the bundled example topology for an offline preview.
- `--region eu` for an EU Kentik tenant.
- `--replace-managed` to clean up stale topology labels after re-cabling.
- `--json` prints the plan as JSON (handy for loading a ServiceNow lookup table).
- `--offline` skips Kentik and only shows the computed labels.

Matching: each topology node is matched to a Kentik device by IP first (`sendingIps`, `deviceSnmpIp`, `nms.ipAddress`), then by hostname ignoring case and domain suffix (`core-sw-01.lab.local` = `core-sw-01`). Unmatched nodes (for example unmanaged APs) are listed and skipped.

**Optional schedule:** re-run after topology changes, or on a timer. Example systemd units (adjust paths and user):

```ini
# /etc/systemd/system/kentik-label-sync.service
[Unit]
Description=Sync CDP topology labels to Kentik devices
After=network-online.target cdp-poller.service

[Service]
Type=oneshot
User=cdp-poller
WorkingDirectory=/opt/grafana-cdp-topology
# Root-readable file outside the kit holding KENTIK_EMAIL= and KENTIK_API_TOKEN=
EnvironmentFile=/etc/kentik-label-sync.env
ExecStart=/usr/bin/python3 /opt/grafana-cdp-topology/kentik_label_sync.py --headend core-sw-01 --site lab --apply --replace-managed

# /etc/systemd/system/kentik-label-sync.timer
[Unit]
Description=Run Kentik label sync every 15 minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=15min

[Install]
WantedBy=timers.target
```

Or cron: `*/15 * * * * cd /opt/grafana-cdp-topology && python3 kentik_label_sync.py --headend core-sw-01 --site lab --apply --replace-managed` (with the credentials in the cron environment). Review a dry run before you schedule `--apply`.

---

## Tests and example data

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python3 -m unittest discover -s tests -v
python3 cdp_poller.py --sample --output-dir sample
# Preview PNG (needs matplotlib and networkx):
# python3 render_preview.py
```

---

## Sources consulted

- Kentik KB: [Grafana](https://kb.kentik.com/docs/grafana), [Dashboards & Querying](https://kb.kentik.com/docs/dashboards-querying), [User Profile (API token)](https://kb.kentik.com/docs/user-profile) (KB Grafana pages updated 2026-06-09)
- Grafana Labs: [Kentik data source](https://grafana.com/grafana/plugins/kentik-connect-datasource/) (listed version 3.0.1)
- Kentik product update: [Alert on Kentik Network Data in Grafana with Plugin v3.0](https://new.kentik.com/alert-on-kentik-network-data-in-grafana-with-plugin-v3.0-3y76CI)
- Grafana: [Node graph](https://grafana.com/docs/grafana/latest/visualizations/panels-visualizations/visualizations/node-graph/), [Configure a Grafana Docker image](https://grafana.com/docs/grafana/latest/setup-grafana/configure-docker/)
- Infinity: [Node graph](https://grafana.com/docs/plugins/yesoreyeram-infinity-datasource/latest/advanced-features/node-graph/), [Install](https://grafana.com/docs/plugins/yesoreyeram-infinity-datasource/latest/installation/), [Configure](https://grafana.com/docs/plugins/yesoreyeram-infinity-datasource/latest/configure/) (catalog version 4.1.8)
- CISCO-CDP-MIB `cdpCacheTable` `1.3.6.1.4.1.9.9.23.1.2.1`; LLDP-MIB `lldpRemTable` `1.0.8802.1.1.2.1.4.1`; IF-MIB `ifName` / `ifOperStatus`
