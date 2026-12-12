from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..models import ProviderError, optional_float, optional_int, require_mapping, utc_now


ROUTER_FIELDS = {
    "router_id",
    "rloc16",
    "ext_address",
    "role",
    "next_hop",
    "path_cost",
    "link_quality_in",
    "link_quality_out",
    "rssi_mean",
    "rssi_last",
    "link_margin",
    "age",
    "allocated",
    "name",
    "is_border_router",
    "version",
}

CHILD_FIELDS = {
    "child_id",
    "rloc16",
    "ext_address",
    "parent_router_id",
    "mode",
    "sleepy",
    "timeout",
    "poll_period",
    "age",
    "link_quality_in",
    "rssi_mean",
    "rssi_last",
    "link_margin",
    "name",
    "is_border_router",
}

CAPABILITY_FIELDS = {
    "router_table",
    "child_table",
    "neighbor_table",
    "route_table",
    "srp_server",
    "backbone_router",
    "nat64",
    "buffer_info",
}


def _iso_age_seconds(observed_at: str, now: datetime) -> int | None:
    try:
        stamp = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None
    return max(0, int((now - stamp.astimezone(timezone.utc)).total_seconds()))


def _normalize_router(value: Any, source_id: str, observed_at: str) -> dict[str, Any]:
    row = require_mapping(value, "router row")
    safe = {key: row.get(key) for key in ROUTER_FIELDS if key in row}
    router_id = optional_int(safe.get("router_id"))
    if router_id is None:
        raise ProviderError("router row is missing router_id")
    return {
        "id": f"router-{router_id}",
        "router_id": router_id,
        "rloc16": safe.get("rloc16"),
        "ext_address": safe.get("ext_address"),
        "role": safe.get("role") or "unknown",
        "next_hop": optional_int(safe.get("next_hop")),
        "path_cost": optional_int(safe.get("path_cost")),
        "link_quality_in": optional_int(safe.get("link_quality_in")),
        "link_quality_out": optional_int(safe.get("link_quality_out")),
        "rssi_mean": optional_float(safe.get("rssi_mean")),
        "rssi_last": optional_float(safe.get("rssi_last")),
        "link_margin": optional_float(safe.get("link_margin")),
        "age": optional_int(safe.get("age")),
        "allocated": safe.get("allocated"),
        "name": safe.get("name"),
        "is_border_router": bool(safe.get("is_border_router")),
        "version": safe.get("version"),
        "source_id": source_id,
        "observed_at": observed_at,
        "status": "ok",
    }


def _normalize_child(value: Any, source_id: str, observed_at: str) -> dict[str, Any]:
    row = require_mapping(value, "child row")
    safe = {key: row.get(key) for key in CHILD_FIELDS if key in row}
    child_id = optional_int(safe.get("child_id"))
    ext_address = safe.get("ext_address")
    if child_id is None or not ext_address:
        raise ProviderError("child row requires child_id and ext_address")
    parent = optional_int(safe.get("parent_router_id"))
    sleepy = safe.get("sleepy")
    if sleepy is None:
        mode = str(safe.get("mode") or "")
        sleepy = "r" not in mode.lower() if mode and set(mode.lower()) <= set("rdn-") else None
    return {
        "id": f"child-{child_id}-{str(ext_address).lower()}",
        "child_id": child_id,
        "rloc16": safe.get("rloc16"),
        "ext_address": str(ext_address).lower(),
        "parent_id": f"router-{parent}" if parent is not None else None,
        "mode": safe.get("mode") or "unknown",
        "sleepy": sleepy if isinstance(sleepy, bool) else None,
        "timeout": optional_int(safe.get("timeout")),
        "poll_period": optional_int(safe.get("poll_period")),
        "age": optional_int(safe.get("age")),
        "link_quality_in": optional_int(safe.get("link_quality_in")),
        "rssi_mean": optional_float(safe.get("rssi_mean")),
        "rssi_last": optional_float(safe.get("rssi_last")),
        "link_margin": optional_float(safe.get("link_margin")),
        "name": safe.get("name"),
        "is_border_router": bool(safe.get("is_border_router")),
        "source_id": source_id,
        "observed_at": observed_at,
        "status": "ok",
    }


def normalize_gl_snapshot(
    payload: Any,
    *,
    source_id: str = "gl-s200-fixture",
    stale_after_seconds: int = 300,
    now: datetime | None = None,
) -> dict[str, Any]:
    root = require_mapping(payload, "GL-S200 payload")
    if root.get("_transport_error"):
        error = str(root.get("_transport_error"))
        status = "timeout" if error == "timeout" else "offline"
        return {
            "source": {
                "id": source_id,
                "provider": "gl_s200",
                "status": status,
                "observed_at": root.get("observed_at") or utc_now(),
                "detail": error,
                "capabilities": {},
            },
            "network": {},
            "routers": [],
            "children": [],
            "routes": [],
        }

    observed_at = str(root.get("observed_at") or utc_now())
    current = now or datetime.now(timezone.utc)
    age_seconds = _iso_age_seconds(observed_at, current)
    stale = age_seconds is not None and age_seconds > stale_after_seconds
    network = require_mapping(root.get("network", {}), "network")
    capabilities = require_mapping(root.get("capabilities", {}), "capabilities")
    safe_capabilities = {
        key: bool(capabilities[key])
        for key in CAPABILITY_FIELDS
        if key in capabilities
    }

    routers: list[dict[str, Any]] = []
    children: list[dict[str, Any]] = []
    errors: list[str] = []
    for row in root.get("routers", []):
        try:
            routers.append(_normalize_router(row, source_id, observed_at))
        except ProviderError as err:
            errors.append(str(err))
    for row in root.get("children", []):
        try:
            children.append(_normalize_child(row, source_id, observed_at))
        except ProviderError as err:
            errors.append(str(err))

    status = "stale" if stale else ("partial" if errors else "ok")
    for row in routers + children:
        row["status"] = status if stale else row["status"]
    return {
        "source": {
            "id": source_id,
            "provider": "gl_s200",
            "status": status,
            "observed_at": observed_at,
            "age_seconds": age_seconds,
            "detail": "; ".join(errors) if errors else None,
            "capabilities": safe_capabilities,
            "firmware": root.get("firmware") or "not_verified",
            "thread_version": root.get("thread_version") or "unknown",
        },
        "network": {
            "id": network.get("id") or "unknown",
            "name": network.get("name") or "unknown",
            "partition_id": network.get("partition_id"),
            "channel": optional_int(network.get("channel")),
            "pan_id": network.get("pan_id"),
            "role": network.get("role") or "unknown",
            "leader_router_id": optional_int(network.get("leader_router_id")),
            "on_mesh_prefixes": list(network.get("on_mesh_prefixes", [])),
            "external_routes": list(network.get("external_routes", [])),
        },
        "routers": routers,
        "children": children,
        "routes": list(root.get("routes", [])),
    }


def last_known_from_failure(
    failure: dict[str, Any], previous: dict[str, Any] | None
) -> dict[str, Any]:
    if not previous:
        return failure
    result = {
        **previous,
        "source": {**failure["source"], "last_known": True},
    }
    for row in result.get("routers", []) + result.get("children", []):
        row["status"] = "last_known"
    return result
