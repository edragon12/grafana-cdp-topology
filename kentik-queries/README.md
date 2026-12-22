# Kentik Show API Call query bodies

The poller does **not** invent a Metrics Explorer / Query API request body.
Copy the JSON from the Kentik portal and replace these placeholders.

## How to export a query

1. In the Kentik portal, open **Metrics Explorer**.
2. Build the query (measurement, metric, group-by dimensions, time range) and click **Run Query**.
3. Open **Actions → Show API Call → JSON Input** (or **For Data** for the cURL, which also shows the exact URL).
4. Paste the JSON into the matching file below (remove this placeholder first).
5. If the cURL URL is not `https://api.kentik.com/api/v5/query/topXdata` (or the EU equivalent), set `KENTIK_QUERY_URL` or `defaults.kentik.query_url` to the URL from that dialog. The Query API article also shows `/api/next/v5/query/topXdata`.

## Suggested queries

| File | Measurement (documented) | Metric | Group by |
| --- | --- | --- | --- |
| `system.json` | `/system` | `online` (device Up/Down) | Device Name |
| `interfaces.json` | `/interfaces/counters` | Oper status (ifOperStatus) | Device Name, Interface Name (and ifIndex if available) |
| `lldp-neighbors.json` | `/lldp/interfaces/neighbors` | any metric the picker requires | the neighbor dimensions shown in the picker |
| `cdp-neighbors.json` | **Not in public docs.** Only fill this in if the measurement appears in *your* Metrics Explorer picker (AI Advisor's internal tool listed `/protocols/cdp/neighbors`; treat that as unverified). | | |

Auth: `X-CH-Auth-Email` and `X-CH-Auth-API-Token` (User Profile → Authentication).
