#!/usr/bin/env python3
"""Poll the live 25-device simulator on loopback and render a preview PNG of the discovered graph."""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "sim"))

import cdp_poller as poller
import sim_network as sim

POS: dict[str, tuple[int, int]] = {
    # Site A (left half)
    "site-a-core-01": (210, 145),
    "site-a-core-02": (430, 145),
    "site-a-dist-01": (210, 290),
    "site-a-dist-02": (430, 290),
    "site-a-acc-01":  (110, 440),
    "site-a-acc-02":  (250, 440),
    "site-a-acc-03":  (390, 440),
    "site-a-acc-04":  (530, 440),
    "site-a-ap-01":   (88,  585),
    "site-a-ap-02":   (201, 585),
    "site-a-ap-03":   (314, 585),
    "site-a-ap-04":   (427, 585),
    "site-a-ap-05":   (540, 585),
    # Site B (right half)
    "site-b-core-01": (850, 145),
    "site-b-core-02": (1070, 145),
    "site-b-dist-01": (850, 290),
    "site-b-dist-02": (1070, 290),
    "site-b-acc-01":  (750, 440),
    "site-b-acc-02":  (890, 440),
    "site-b-acc-03":  (1030, 440),
    "site-b-acc-04":  (1170, 440),
    "site-b-ap-01":   (750, 585),
    "site-b-ap-02":   (890, 585),
    "site-b-ap-03":   (1030, 585),
    "site-b-ap-04":   (1170, 585),
}


def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"] if bold
        else ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
    )
    for path in candidates:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def main() -> None:
    port = 16162
    devices = sim.build_devices("127.0.200")
    server = sim.SimServer(devices=devices, port=port, community="public", control_host="127.0.0.1", control_port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while len(server.sockets) < 25 and time.monotonic() < deadline:
        time.sleep(0.05)

    try:
        seeds = [
            poller.SeedDevice(
                name=d.name,
                host=f"{d.ip}:{port}",
                creds=poller.SnmpCreds(version="2c", community="public", timeout=1.0, retries=0),
            )
            for d in devices.values()
        ]
        backend = poller.BuiltinSnmpBackend()
        payload = poller.run_poll(seeds, {"source": "snmp", "walk_lldp": True, "poll_concurrency": 8}, seeds[0].creds, backend)
    finally:
        server.stop_event.set()
        thread.join(timeout=3.0)

    nodes = payload["nodes"]
    edges = payload["edges"]
    assert len(nodes) == 25 and len(edges) == 39, f"unexpected counts: {len(nodes)} nodes, {len(edges)} edges"

    W, H = 1280, 675
    img = Image.new("RGB", (W, H), "#f8fafc")
    draw = ImageDraw.Draw(img)

    f_title = load_font(22, bold=True)
    f_sub = load_font(13)
    f_sec = load_font(14, bold=True)
    f_node = load_font(11, bold=True)
    f_stat = load_font(10)

    draw.text((28, 18), "Discovered Simulated Network — Live SNMP v2c Poll Preview", fill="#0f172a", font=f_title)
    draw.text(
        (28, 48),
        f"Discovered {len(nodes)} nodes, {len(edges)} CDP+LLDP links in {payload['meta']['poll_seconds']}s  |  Green = Up   Yellow = Warning   Red = Down",
        fill="#475569",
        font=f_sub,
    )

    # Site background panels
    draw.rounded_rectangle([24, 82, 608, 648], radius=12, fill="#ffffff", outline="#bfdbfe", width=2)
    draw.text((40, 92), "Site A (13 devices)", fill="#1e3a8a", font=f_sec)

    draw.rounded_rectangle([672, 82, 1256, 648], radius=12, fill="#ffffff", outline="#ddd6fe", width=2)
    draw.text((688, 92), "Site B (12 devices)", fill="#4c1d95", font=f_sec)

    # Draw edges first
    for edge in edges:
        src, dst = edge["source"], edge["target"]
        if src not in POS or dst not in POS:
            continue
        x1, y1 = POS[src]
        x2, y2 = POS[dst]
        is_wan = ("site-a-" in src and "site-b-" in dst) or ("site-b-" in src and "site-a-" in dst)
        color = "#0284c7" if (is_wan and edge["secondarystat"] == "Up") else edge["color"]
        if is_wan:
            # Offset the two WAN links slightly so both lines are distinct
            dy = -9 if "core-01" in src else 9
            draw.line([(x1, y1 + dy), (x2, y2 + dy)], fill=color, width=3)
        else:
            draw.line([(x1, y1), (x2, y2)], fill=color, width=2)

    # WAN badge drawn on top of WAN lines
    draw.rounded_rectangle([612, 127, 668, 163], radius=6, fill="#e0f2fe", outline="#0284c7", width=2)
    draw.text((621, 137), "WAN", fill="#0369a1", font=f_sec)

    # Draw nodes
    for node in nodes:
        nid = node["id"]
        if nid not in POS:
            continue
        x, y = POS[nid]
        rw, rh = 49, 22
        status = node["mainstat"]
        if status == "Up":
            fill, outline, status_fill = "#dcfce7", "#16a34a", "#166534"
        elif status == "Warning":
            fill, outline, status_fill = "#fef9c3", "#ca8a04", "#854d0e"
        else:
            fill, outline, status_fill = "#fee2e2", "#dc2626", "#991b1b"
        draw.rounded_rectangle([x - rw, y - rh, x + rw, y + rh], radius=8, fill=fill, outline=outline, width=2)
        tb = draw.textbbox((0, 0), nid, font=f_node)
        tw = tb[2] - tb[0]
        draw.text((x - tw / 2, y - 14), nid, fill="#0f172a", font=f_node)
        sb = draw.textbbox((0, 0), status, font=f_stat)
        sw = sb[2] - sb[0]
        draw.text((x - sw / 2, y + 3), status, fill=status_fill, font=f_stat)

    out_png = ROOT / "docs" / "images" / "simulated-topology-preview.png"
    img.save(out_png)
    print(f"Wrote {out_png} ({len(nodes)} nodes, {len(edges)} edges)")


if __name__ == "__main__":
    main()
