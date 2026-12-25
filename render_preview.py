#!/usr/bin/env python3
"""Draw a screenshot-like preview of the bundled example topology (not live data)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import networkx as nx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from cdp_poller import build_topology, graph_payload, sample_snapshots  # noqa: E402


# Layered positions for the generic example (left-to-right: WAN, edge, core, access, wireless)
POSITIONS = {
    "wan-peer-01": (0.0, 1.0),
    "edge-fw-01": (1.2, 1.0),
    "core-sw-01": (2.5, 1.0),
    "access-sw-01": (3.8, 1.7),
    "access-sw-02": (3.8, 0.3),
    "ap-floor1-01": (5.1, 2.2),
    "ap-floor1-02": (5.1, 1.2),
}


def main() -> None:
    out_dir = ROOT / "sample"
    out_dir.mkdir(exist_ok=True)
    nodes, edges, meta = build_topology(sample_snapshots())
    meta["note"] = "Bundled example data. Not from a real network."
    payload = graph_payload(nodes, edges, meta)
    (out_dir / "graph.json").write_text(json.dumps(payload, indent=2) + "\n")
    (out_dir / "nodes.json").write_text(json.dumps(nodes, indent=2) + "\n")
    (out_dir / "edges.json").write_text(json.dumps(edges, indent=2) + "\n")

    graph = nx.Graph()
    colors = {}
    labels = {}
    for node in nodes:
        graph.add_node(node["id"])
        colors[node["id"]] = node["color"]
        status = node.get("mainstat") or ""
        labels[node["id"]] = f"{node['title']}\n{status}"
    edge_colors = []
    edge_labels = {}
    for edge in edges:
        graph.add_edge(edge["source"], edge["target"])
        edge_colors.append(edge["color"])
        edge_labels[(edge["source"], edge["target"])] = edge.get("mainstat", "")

    pos = {n: POSITIONS.get(n, (0.0, 0.0)) for n in graph.nodes}
    fig, ax = plt.subplots(figsize=(12.5, 6.2), facecolor="white")
    ax.set_facecolor("#f7f8fa")
    nx.draw_networkx_edges(graph, pos, ax=ax, edge_color=edge_colors, width=2.4)
    nx.draw_networkx_nodes(
        graph,
        pos,
        ax=ax,
        node_color=[colors[n] for n in graph.nodes],
        node_size=2200,
        edgecolors="#222",
        linewidths=0.6,
    )
    nx.draw_networkx_labels(graph, pos, labels=labels, ax=ax, font_size=8, font_color="#111")
    nx.draw_networkx_edge_labels(graph, pos, edge_labels=edge_labels, ax=ax, font_size=6.5, label_pos=0.5)

    ax.text(
        0.0,
        2.55,
        "Example data  —  not a live network",
        fontsize=14,
        fontweight="bold",
        color="#222",
    )
    ax.text(
        0.0,
        2.35,
        "Green = seed up   Yellow = Warning   Red = seed or link down   Gray = unmanaged CDP/LLDP neighbor",
        fontsize=9,
        color="#444",
    )
    ax.set_axis_off()
    ax.set_xlim(-0.6, 5.9)
    ax.set_ylim(-0.2, 2.7)
    fig.tight_layout()
    png = out_dir / "topology_preview.png"
    fig.savefig(png, dpi=140)
    plt.close(fig)
    print(f"wrote {png}")
    print(f"wrote {out_dir / 'nodes.json'}, edges.json, graph.json")


if __name__ == "__main__":
    main()
