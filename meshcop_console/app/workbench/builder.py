from __future__ import annotations

from typing import Any

from .providers.gl_s200 import normalize_gl_snapshot
from .providers.matter import correlate_thread_and_matter, normalize_matter_snapshot


def build_snapshot(
    gl_payload: dict[str, Any], matter_payload: dict[str, Any], snapshot_id: str
) -> dict[str, Any]:
    thread = normalize_gl_snapshot(gl_payload, stale_after_seconds=315360000)
    matter = normalize_matter_snapshot(matter_payload)
    network_id = thread["network"].get("id")
    thread_devices = [
        {**row, "network_id": network_id}
        for row in thread["routers"] + thread["children"]
    ]
    correlations = correlate_thread_and_matter(thread_devices, matter["nodes"])
    observed_at = max(
        str(thread["source"].get("observed_at")),
        str(matter["source"].get("observed_at")),
    )
    return {
        "snapshot_id": snapshot_id,
        "observed_at": observed_at,
        "fixture_mode": True,
        "sources": [thread["source"], matter["source"]],
        "thread": {
            "network": thread["network"],
            "routers": thread["routers"],
            "children": thread["children"],
            "routes": thread["routes"],
        },
        "matter": {"nodes": matter["nodes"]},
        "correlations": correlations,
    }


def build_live_snapshot(
    thread_fragments: list[dict[str, Any]],
    matter: dict[str, Any],
    snapshot_id: str,
) -> dict[str, Any]:
    """Combine owned provider projections without inventing cross-source facts."""
    sources = [fragment["source"] for fragment in thread_fragments]
    sources.append(matter["source"])
    networks = [fragment.get("network", {}) for fragment in thread_fragments]
    networks = [network for network in networks if network]
    routers = [row for fragment in thread_fragments for row in fragment.get("routers", [])]
    children = [row for fragment in thread_fragments for row in fragment.get("children", [])]
    routes = [row for fragment in thread_fragments for row in fragment.get("routes", [])]
    thread_devices = []
    for row in routers + children:
        network_id = row.get("network_id")
        if network_id is None:
            source_network = next(
                (
                    network
                    for network in networks
                    if network.get("source_id") == row.get("source_id")
                ),
                {},
            )
            network_id = source_network.get("id")
        thread_devices.append({**row, "network_id": network_id})
    correlations = correlate_thread_and_matter(thread_devices, matter.get("nodes", []))
    observed_values = [str(source.get("observed_at")) for source in sources if source.get("observed_at")]
    return {
        "snapshot_id": snapshot_id,
        "observed_at": max(observed_values) if observed_values else None,
        "fixture_mode": False,
        "read_only": True,
        "sources": sources,
        "thread": {
            "network": networks[0] if networks else {},
            "networks": networks,
            "routers": routers,
            "children": children,
            "routes": routes,
        },
        "matter": {"nodes": matter.get("nodes", [])},
        "correlations": correlations,
    }
