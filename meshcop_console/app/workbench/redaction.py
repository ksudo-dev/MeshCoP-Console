from __future__ import annotations

from hashlib import sha256
from hmac import new as hmac_new
from secrets import token_bytes
from typing import Any


SOURCE_FIELDS = {
    "id",
    "provider",
    "provider_version",
    "status",
    "observer_id",
    "source_method",
    "observed_at",
    "received_at",
    "expires_at",
    "active_query",
    "effect_class",
    "source_epoch",
    "confidence",
    "raw_field_version",
    "age_seconds",
    "firmware",
    "thread_version",
    "server_version",
    "last_known",
}
THREAD_ROW_FIELDS = {
    "id",
    "router_id",
    "child_id",
    "role",
    "next_hop",
    "path_cost",
    "link_quality_in",
    "link_quality_out",
    "rssi_mean",
    "rssi_last",
    "link_margin",
    "age",
    "mode",
    "sleepy",
    "timeout",
    "poll_period",
    "parent_id",
    "source_id",
    "observer_id",
    "source_method",
    "received_at",
    "confidence",
    "observed_at",
    "status",
}
MATTER_FIELDS = {
    "id",
    "endpoint",
    "available",
    "status",
    "commissioning_state",
    "vendor_id",
    "product_id",
    "software_version",
    "transport",
    "ha_area_id",
    "source_id",
    "observer_id",
    "source_method",
    "received_at",
    "confidence",
    "device_epoch",
    "observed_at",
    "bridge_parent_node_id",
}
CORRELATION_FIELDS = {
    "matter_id",
    "thread_id",
    "status",
    "evidence",
    "reason",
    "candidate_thread_ids",
}
INCIDENT_FIELDS = {
    "id",
    "kind",
    "severity",
    "observed_at",
    "subject_id",
    "before",
    "after",
    "confidence",
    "source_id",
}


def _alias(value: Any, namespace: str, salt: bytes) -> str | None:
    if value is None:
        return None
    digest = hmac_new(salt, f"{namespace}:{value}".encode(), sha256).hexdigest()[:12]
    return f"{namespace}-{digest}"


def _safe(row: dict[str, Any], fields: set[str]) -> dict[str, Any]:
    return {key: row[key] for key in fields if key in row}


def _identity_namespace(kind: str, key: str, value: Any, row: dict[str, Any]) -> str:
    if key == "id":
        return {
            "source": "source",
            "router": "thread",
            "child": "thread",
            "matter": "matter",
            "incident": "incident",
        }.get(kind, kind)
    if key in {"parent_id", "thread_id", "from_id", "to_id"}:
        return "thread"
    if key == "matter_id":
        return "matter"
    if key == "source_id":
        return "source"
    if key == "subject_id":
        incident_kind = row.get("kind")
        if incident_kind == "thread_parent_change":
            return "thread"
        if incident_kind == "matter_availability_failure":
            return "matter"
        if incident_kind == "source_offline":
            return "source"
        return "subject"
    if key == "observer_id" and isinstance(value, str) and (
        value.startswith("router-") or ":router:" in value
    ):
        return "thread"
    return {
        "observer_id": "observer",
        "source_epoch": "source_epoch",
        "device_epoch": "device_epoch",
        "bridge_parent_node_id": "matter_node",
        "ha_area_id": "area",
    }.get(key, key)


def _pseudonymize_row(
    row: dict[str, Any], fields: set[str], kind: str, salt: bytes
) -> dict[str, Any]:
    clean = _safe(row, fields)
    for key in (
        "id",
        "parent_id",
        "from_id",
        "to_id",
        "source_id",
        "observer_id",
        "source_epoch",
        "device_epoch",
        "bridge_parent_node_id",
        "thread_id",
        "matter_id",
        "subject_id",
        "ha_area_id",
    ):
        if key in clean:
            clean[key] = _alias(
                clean[key], _identity_namespace(kind, key, clean[key], row), salt
            )
    for key in ("before", "after"):
        if key in clean and isinstance(clean[key], str) and (
            row.get("kind") == "thread_parent_change"
            or clean[key].startswith("router-")
            or clean[key].startswith("child-")
            or clean[key].startswith("matter-")
        ):
            namespace = "matter" if clean[key].startswith("matter-") else "thread"
            clean[key] = _alias(clean[key], namespace, salt)
    if "candidate_thread_ids" in clean:
        clean["candidate_thread_ids"] = [
            _alias(item, "thread", salt) for item in clean["candidate_thread_ids"]
        ]
    clean["record_type"] = kind
    return clean


def sanitized_export(
    snapshot: dict[str, Any], incidents: list[dict[str, Any]], *, salt: bytes | None = None,
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from .scope import thread_snapshot, thread_incidents
    snapshot = thread_snapshot(snapshot)
    incidents = thread_incidents(incidents, [snapshot, *(thread_snapshot(s) for s in history or [])])
    bundle_salt = salt or token_bytes(32)
    thread = snapshot.get("thread", {})
    matter = snapshot.get("matter", {})
    return {
        "schema": "meshcop-console-export-v1",
        "snapshot_id": _alias(snapshot.get("snapshot_id"), "snapshot", bundle_salt),
        "observed_at": snapshot.get("observed_at"),
        "sources": [
            _pseudonymize_row(row, SOURCE_FIELDS, "source", bundle_salt)
            for row in snapshot.get("sources", [])
        ],
        "network": {
            "id": _alias(thread.get("network", {}).get("id"), "network", bundle_salt),
            "partition_id": _alias(
                thread.get("network", {}).get("partition_id"), "partition", bundle_salt
            ),
            "channel": thread.get("network", {}).get("channel"),
            "role": thread.get("network", {}).get("role"),
        },
        "routers": [
            _pseudonymize_row(row, THREAD_ROW_FIELDS, "router", bundle_salt)
            for row in thread.get("routers", [])
        ],
        "children": [
            _pseudonymize_row(row, THREAD_ROW_FIELDS, "child", bundle_salt)
            for row in thread.get("children", [])
        ],
        "stale_devices": [
            _pseudonymize_row(row, THREAD_ROW_FIELDS, "router", bundle_salt)
            for row in thread.get("stale_devices", [])
        ],
        "links": [
            _pseudonymize_row(row, {"from_id", "to_id", "source_id", "observed_at", "timestamp_kind",
                                    "strength", "rssi_last", "rssi_mean", "lqi", "link_margin", "path_cost"},
                              "link", bundle_salt)
            for row in thread.get("links", [])
        ],
        "matter": [
            _pseudonymize_row(row, MATTER_FIELDS, "matter", bundle_salt)
            for row in matter.get("nodes", [])
        ],
        "correlations": [
            _pseudonymize_row(row, CORRELATION_FIELDS, "correlation", bundle_salt)
            for row in snapshot.get("correlations", [])
        ],
        "incidents": [
            _pseudonymize_row(row, INCIDENT_FIELDS, "incident", bundle_salt)
            for row in incidents
        ],
    }
