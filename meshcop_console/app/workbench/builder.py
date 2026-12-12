from __future__ import annotations

from typing import Any

from .scope import thread_snapshot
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
    return thread_snapshot({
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
    })


def build_live_snapshot(
    thread_fragments: list[dict[str, Any]],
    matter: dict[str, Any],
    snapshot_id: str,
    *,
    stale_after_seconds: int = 900,
    previous_devices: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Merge live provider fragments on extended address.

    Cross-source identity is the extended address; names from mDNS win over
    vendor labels. Devices that vanish or report offline move to the stale
    grouping instead of disappearing.
    """
    from .correlate import merge_fragments

    merged = merge_fragments(
        thread_fragments,
        stale_after_seconds=stale_after_seconds,
        previous_devices=previous_devices,
    )
    sources = list(merged["sources"])
    if matter.get("source") and not any(s.get("id") == matter["source"].get("id") for s in sources):
        sources.append(matter["source"])
    if not sources:
        sources.append({"id": "configuration", "provider": "configuration", "status": "unsupported",
                        "detail": "No evidence providers configured", "observed_at": None})
    networks = merged["networks"]
    primary_network = networks[0] if networks else {}
    thread_devices = [
        {**row, "network_id": row.get("network_id")}
        for row in merged["routers"] + merged["children"] + [r for r in merged["stale_devices"] if r.get("status") == "offline"]
    ]
    correlations = correlate_thread_and_matter(thread_devices, matter.get("nodes", []))
    observed_values = [str(source.get("observed_at")) for source in sources if source.get("observed_at")]
    return thread_snapshot({
        "snapshot_id": snapshot_id,
        "observed_at": max(observed_values) if observed_values else None,
        "fixture_mode": False,
        "read_only": True,
        "sources": sources,
        "thread": {
            "network": primary_network,
            "networks": networks,
            "routers": merged["routers"],
            "children": merged["children"],
            "routes": [],
            "links": merged["links"],
            "stale_devices": merged["stale_devices"],
            "border_routers": merged["border_routers"],
        },
        "matter": {"nodes": matter.get("nodes", [])},
        "correlations": correlations,
    })
