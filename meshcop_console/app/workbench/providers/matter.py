from __future__ import annotations

from typing import Any

from ..models import ProviderError, optional_int, require_mapping, utc_now


MATTER_FIELDS = {
    "node_id",
    "endpoint",
    "fabric_index",
    "epoch",
    "available",
    "commissioning_state",
    "vendor_id",
    "product_id",
    "software_version",
    "device_type",
    "transport",
    "thread_network_id",
    "thread_ext_address",
    "ha_device_id",
    "ha_area_id",
    "ha_name",
    "last_event",
    "clusters",
    "attribute_errors",
    "bridge_parent_node_id",
    "endpoint_parent",
    "diagnostics",
}


def normalize_matter_snapshot(payload: Any, *, source_id: str = "matter-fixture") -> dict[str, Any]:
    root = require_mapping(payload, "Matter payload")
    observed_at = str(root.get("observed_at") or utc_now())
    nodes: list[dict[str, Any]] = []
    errors: list[str] = []
    for raw in root.get("nodes", []):
        try:
            row = require_mapping(raw, "Matter node")
            safe = {key: row.get(key) for key in MATTER_FIELDS if key in row}
            if safe.get("transport") != "thread":
                continue
            node_id = safe.get("node_id")
            endpoint = optional_int(safe.get("endpoint"))
            if node_id is None or endpoint is None:
                raise ProviderError("Matter node requires node_id and endpoint")
            available = safe.get("available")
            status = "ok" if available is True else ("offline" if available is False else "unknown")
            nodes.append(
                {
                    "id": f"matter-{node_id}-ep-{endpoint}",
                    "node_id": str(node_id),
                    "endpoint": endpoint,
                    "fabric_index": optional_int(safe.get("fabric_index")),
                    "epoch": str(safe.get("epoch") or "unknown"),
                    "available": available,
                    "status": status,
                    "commissioning_state": safe.get("commissioning_state") or "unknown",
                    "vendor_id": safe.get("vendor_id"),
                    "product_id": safe.get("product_id"),
                    "software_version": safe.get("software_version"),
                    "device_type": safe.get("device_type") or "unknown",
                    "transport": safe.get("transport") or "unknown",
                    "thread_network_id": safe.get("thread_network_id"),
                    "thread_ext_address": str(safe.get("thread_ext_address")).lower()
                    if safe.get("thread_ext_address")
                    else None,
                    "ha_device_id": safe.get("ha_device_id"),
                    "ha_area_id": safe.get("ha_area_id"),
                    "ha_name": safe.get("ha_name") or "Unmapped Matter node",
                    "last_event": safe.get("last_event"),
                    "clusters": list(safe.get("clusters") or []),
                    "attribute_errors": list(safe.get("attribute_errors") or []),
                    "bridge_parent_node_id": safe.get("bridge_parent_node_id"),
                    "endpoint_parent": safe.get("endpoint_parent"),
                    "diagnostics": {str(k): v for k, v in (safe.get("diagnostics") or {}).items() if isinstance(v, (int, float, bool))},
                    "source_id": source_id,
                    "observed_at": observed_at,
                }
            )
        except ProviderError as err:
            errors.append(str(err))
    return {
        "source": {
            "id": source_id,
            "provider": "matter_server",
            "status": "partial" if errors else ("ok" if nodes else "unknown"),
            "observed_at": observed_at,
            "detail": "; ".join(errors) if errors else None,
            "server_version": root.get("server_version") or "not_verified",
        },
        "nodes": nodes,
    }


def correlate_thread_and_matter(
    thread_devices: list[dict[str, Any]], matter_nodes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    correlations: list[dict[str, Any]] = []
    claimed_thread_ids: set[str] = set()
    claims = {}
    for row in matter_nodes:
        if row.get("transport") == "thread":
            identity = (row.get("thread_network_id"), row.get("thread_ext_address"))
            owner = (row.get("fabric_index"), row.get("epoch"), row.get("node_id") or row["id"])
            claims.setdefault(identity, set()).add(owner)
    for matter in matter_nodes:
        ext_address = matter.get("thread_ext_address")
        network_id = matter.get("thread_network_id")
        if matter.get("transport") != "thread" or not ext_address:
            correlations.append(
                {
                    "matter_id": matter["id"],
                    "thread_id": None,
                    "status": "unmapped",
                    "evidence": [],
                    "reason": "No explicit Thread identity evidence",
                }
            )
            continue
        candidates = [
            device
            for device in thread_devices
            if device.get("ext_address") == ext_address
            and (not network_id or device.get("network_id") == network_id)
        ]
        if not network_id:
            correlations.append(
                {
                    "matter_id": matter["id"],
                    "thread_id": None,
                    "status": "ambiguous" if candidates else "unmapped",
                    "evidence": ["extended_address"],
                    "reason": "Thread network scope is missing",
                    "candidate_thread_ids": [row["id"] for row in candidates],
                }
            )
        elif len(candidates) == 1 and len(claims[network_id, ext_address]) == 1:
            match = candidates[0]
            claimed_thread_ids.add(match["id"])
            correlations.append(
                {
                    "matter_id": matter["id"],
                    "thread_id": match["id"],
                    "status": "matched",
                    "evidence": ["thread_network_id", "extended_address"],
                    "reason": "Exact scoped Thread identity",
                }
            )
        elif candidates:
            correlations.append(
                {
                    "matter_id": matter["id"],
                    "thread_id": None,
                    "status": "ambiguous",
                    "evidence": ["thread_network_id", "extended_address"],
                    "reason": "Identity evidence resolves to multiple records",
                    "candidate_thread_ids": [row["id"] for row in candidates],
                }
            )
        else:
            correlations.append(
                {
                    "matter_id": matter["id"],
                    "thread_id": None,
                    "status": "unmapped",
                    "evidence": ["thread_network_id", "extended_address"],
                    "reason": "No Thread record has the asserted identity",
                }
            )
    for device in thread_devices:
        if device["id"] not in claimed_thread_ids:
            correlations.append(
                {
                    "matter_id": None,
                    "thread_id": device["id"],
                    "status": "thread_only",
                    "evidence": [],
                    "reason": "Visible in Thread evidence without a confirmed Matter node",
                }
            )
    return correlations
