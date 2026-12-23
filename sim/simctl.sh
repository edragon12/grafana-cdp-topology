#!/usr/bin/env bash
# Simple one-command controller for the optional 25-device simulated network.
# Preserves your real devices.yaml and .env at all times.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${REPO_DIR}"

COMPOSE_SIM=(docker compose -f docker-compose.yml -f docker-compose.sim.yml)

usage() {
  cat <<'EOF'
Usage: ./sim/simctl.sh <command> [target]

Commands:
  start               Start the kit WITH the 25-device simulated network
  stop                Stop the simulated network and return to real devices.yaml only
  status              Show all 25 simulated devices and their UP / WARN / DOWN state
  warn <target>       Put one device or site (site-a, site-b) into Warning (still answers SNMP,
                      one unused port goes down, so the map shows it yellow)
  down <target>       Take one device (e.g. site-a-dist-01) or site (site-a, site-b) down
  up <target>         Bring one device, a site (site-a, site-b), or all back up
EOF
}

api_call() {
  local method="$1"
  local path="$2"
  docker exec cdp-sim-net python -c "import urllib.request, sys; req = urllib.request.Request('http://127.0.0.1:8099' + sys.argv[2], method=sys.argv[1]); r = urllib.request.urlopen(req, timeout=5); print(r.read().decode())" "${method}" "${path}"
}

cmd="${1:-help}"
case "${cmd}" in
  start)
    # --force-recreate restarts the poller (loads the latest cdp_poller.py) and
    # Grafana (re-reads the provisioned dashboard JSON, e.g. the full-width
    # Layered layout) even when only bind-mounted files changed.
    "${COMPOSE_SIM[@]}" up -d --build --force-recreate
    "${COMPOSE_SIM[@]}" restart grafana >/dev/null 2>&1 || true
    echo "Simulated network started (25 devices on ${SIM_SUBNET_PREFIX:-172.30.200}.11-.35)."
    echo "Poller and Grafana were restarted so updated code and dashboard layout are loaded."
    echo "Check status with: ./sim/simctl.sh status"
    echo "In Grafana, reload the dashboard page (Ctrl+Shift+R) to see the new layout."
    ;;
  stop)
    docker rm -f cdp-sim-net >/dev/null 2>&1 || true
    docker compose up -d
    echo "Simulated network stopped. Poller is now running with your devices.yaml only."
    ;;
  status)
    docker exec cdp-sim-net python -c "import json, urllib.request; d = json.loads(urllib.request.urlopen('http://127.0.0.1:8099/status', timeout=5).read()); print(f'Simulated devices: {d[\"up\"]} UP, {d.get(\"warn\", 0)} WARN, {d[\"down\"]} DOWN (of {d[\"total\"]})'); print(f'{\"DEVICE\":<18} {\"SITE\":<8} {\"TIER\":<8} {\"IP\":<16} STATE'); [print(f'{r[\"name\"]:<18} {r[\"site\"]:<8} {r[\"tier\"]:<8} {r[\"ip\"]:<16} {r.get(\"state\") or (\"UP\" if r[\"up\"] else \"DOWN\")}') for r in d['devices']]"
    ;;
  down)
    target="${2:-}"
    if [ -z "${target}" ]; then
      echo "Specify a device name (e.g. site-a-dist-01) or site (site-a, site-b)." >&2
      exit 2
    fi
    api_call POST "/down/${target}"
    ;;
  warn)
    target="${2:-}"
    if [ -z "${target}" ]; then
      echo "Specify a device name (e.g. site-a-acc-02) or site (site-a, site-b)." >&2
      exit 2
    fi
    api_call POST "/warn/${target}"
    ;;
  up)
    target="${2:-all}"
    api_call POST "/up/${target}"
    ;;
  *)
    usage
    exit 1
    ;;
esac
