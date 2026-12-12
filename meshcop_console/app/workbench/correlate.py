"""Cross-source correlation for live mode.

Every provider reports devices under its own naming, but they all report
the 802.15.4 extended address, so live fragments are merged on that key:

- one canonical row per extended address, with the contributing source ids
  recorded on the row;
- friendly names from mDNS win over vendor names, which win over generic
  labels (the GL panel's weakness is calling every border router
  "BorderRouter" because it never makes this join);
- links from neighbor/route tables are deduplicated by device pair and
  resolved to canonical row ids;
- devices a source explicitly reports offline, or that vanish between
  polls, move to a stale grouping with their last-seen time. They are
  never silently dropped.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .models import norm_ext

_NAME_PRECEDENCE = {"mdns": 4, "matter_server": 3, "gl_s200": 2, "otbr": 1}
_ROLE_RANK = {"leader": 4, "router": 3, "reed": 2, "child": 1, "unknown": 0}


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and value > 0:
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _merge_row(existing: dict[str, Any], incoming: dict[str, Any], provider: str) -> dict[str, Any]:
    merged = dict(existing)
    for key, value in incoming.items():
        if value is None:
            continue
        if key == "name":
            current = merged.get("name")
            if not current or _NAME_PRECEDENCE.get(provider, 0) >= _NAME_PRECEDENCE.get(
                merged.get("_name_provider", ""), 0
            ):
                merged["name"] = value
                merged["_name_provider"] = provider
            continue
        if key == "role":
            if _ROLE_RANK.get(str(value), 0) >= _ROLE_RANK.get(str(merged.get("role", "unknown")), 0):
                merged["role"] = value
            continue
        if key == "is_border_router":
            merged["is_border_router"] = bool(merged.get("is_border_router")) or bool(value)
            continue
        if key in ("id",):
            # Prefer ids that carry a router number over address-only ids.
            if str(value).startswith("router-") and not str(merged.get("id", "")).startswith("router-"):
                merged["id"] = value
            continue
        if merged.get(key) is None:
            merged[key] = value
    sources = list(merged.get("sources") or [])
    source_id = incoming.get("source_id")
    if source_id and source_id not in sources:
        sources.append(source_id)
    merged["sources"] = sources
    observed = _parse_time(incoming.get("observed_at"))
    last_seen = _parse_time(merged.get("last_seen_at"))
    if observed and (last_seen is None or observed > last_seen):
        merged["last_seen_at"] = incoming.get("observed_at")
        merged["observed_at"] = incoming.get("observed_at")
    if incoming.get("is_online") is False:
        merged["is_online"] = False
    elif incoming.get("is_online") is True and merged.get("is_online") is not False:
        merged["is_online"] = True
    return merged


def merge_fragments(
    fragments: list[dict[str, Any]],
    *,
    stale_after_seconds: int = 900,
    now: datetime | None = None,
    previous_devices: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(timezone.utc)
    sources = [fragment["source"] for fragment in fragments if fragment.get("source")]
    networks = [
        fragment["network"]
        for fragment in fragments
        if fragment.get("network")
    ]
    providers = {
        str(fragment["source"].get("id")): str(fragment["source"].get("provider"))
        for fragment in fragments
        if fragment.get("source")
    }

    by_ext: dict[tuple, dict[str, Any]] = {}
    unkeyed: list[dict[str, Any]] = []
    child_exts: set[tuple] = set()

    def scope_key(row):
        return row.get("network_id") or ("unscoped", row.get("source_id"))

    def absorb(row: dict[str, Any], *, is_child: bool) -> None:
        ext = norm_ext(row.get("ext_address"))
        provider = providers.get(str(row.get("source_id")), "")
        if not ext:
            unkeyed.append(dict(row))
            return
        if is_child:
            child_exts.add((scope_key(row), ext))
        ext = (scope_key(row), ext)
        base = by_ext.get(ext)
        if base is None:
            base = dict(row)
            base["sources"] = [row.get("source_id")] if row.get("source_id") else []
            base["last_seen_at"] = row.get("observed_at")
            if row.get("name"):
                base["_name_provider"] = provider
            by_ext[ext] = base
        else:
            by_ext[ext] = _merge_row(base, row, provider)

    for fragment in fragments:
        for row in fragment.get("routers", []):
            absorb({**row, "network_id": row.get("network_id", fragment.get("network", {}).get("id"))}, is_child=False)
        for row in fragment.get("children", []):
            absorb({**row, "network_id": row.get("network_id", fragment.get("network", {}).get("id"))}, is_child=True)

    routers: list[dict[str, Any]] = []
    children: list[dict[str, Any]] = []
    stale_devices: list[dict[str, Any]] = []
    seen_exts = set(by_ext)
    current_ids = {r.get("id") for r in [*by_ext.values(), *unkeyed]}
    for ext, row in by_ext.items():
        row.pop("_name_provider", None)
        role = str(row.get("role", "unknown"))
        is_child = (
            ext in child_exts
            and row.get("router_id") is None
            and role not in ("leader", "router", "reed")
        )
        last_seen = _parse_time(row.get("last_seen_at"))
        age = (current - last_seen).total_seconds() if last_seen else None
        row["age_seconds"] = int(age) if age is not None else None
        if row.get("is_online") is False:
            row["status"] = "offline"
            stale_devices.append(row)
        elif age is not None and age > stale_after_seconds:
            row["status"] = "stale"
            stale_devices.append(row)
        elif is_child:
            children.append(row)
        else:
            routers.append(row)
    for row in unkeyed:
        if row.get("is_online") is False:
            row["status"] = "offline"
            stale_devices.append(row)
            continue
        (children if row.get("child_id") is not None or row.get("role") in ("end_device", "sleepy_end_device") else routers).append(row)

    # Devices present in the previous poll but absent now are carried
    # forward once as stale, with their original last-seen time.
    if previous_devices:
        for previous in previous_devices:
            ext = norm_ext(previous.get("ext_address"))
            if previous.get("id") in current_ids or previous.get("carried_forward"):
                continue
            if ext and (scope_key(previous), ext) not in seen_exts:
                carried = dict(previous)
                carried["status"] = "stale"
                carried["carried_forward"] = True
                last_seen = _parse_time(carried.get("last_seen_at") or carried.get("observed_at"))
                carried["age_seconds"] = (
                    int((current - last_seen).total_seconds()) if last_seen else None
                )
                stale_devices.append(carried)

    network_ids = {n.get("id") for n in networks}
    for row in routers + children + stale_devices:
        scope = row.get("network_id")
        if scope and scope not in network_ids:
            networks.append({"id": scope, "source_id": row.get("source_id")})
            network_ids.add(scope)

    id_by_ext = {}
    for row in routers + children + stale_devices:
        ext = norm_ext(row.get("ext_address"))
        if ext:
            id_by_ext[(scope_key(row), ext)] = row.get("id")

    links: list[dict[str, Any]] = []
    link_index: dict[tuple[str, str], dict[str, Any]] = {}
    for fragment in fragments:
        for link in fragment.get("links", []):
            from_ext = norm_ext(link.get("from_ext"))
            to_ext = norm_ext(link.get("to_ext"))
            scope = link.get("network_id", fragment.get("network", {}).get("id")) or ("unscoped", fragment.get("source", {}).get("id"))
            from_id = id_by_ext.get((scope, from_ext)) or link.get("from_id")
            to_id = id_by_ext.get((scope, to_ext)) or link.get("to_id")
            if not from_id or not to_id or from_id == to_id:
                continue
            key = (scope, from_id, to_id, link.get("source_id") or fragment["source"].get("id"))
            existing = link_index.get(key)
            if existing is None:
                existing = {
                    "from_ext": from_ext,
                    "to_ext": to_ext,
                    **link,
                    "from_id": from_id,
                    "to_id": to_id,
                    "source_id": fragment["source"].get("id") if fragment.get("source") else None,
                    "observed_at": link.get("observed_at"),
                }
                link_index[key] = existing
                links.append(existing)
            for field in ("rssi_mean", "rssi_last", "lqi", "link_quality_in", "lqi_in", "lqi_out", "path_cost", "link_margin"):
                if existing.get(field) is None and link.get(field) is not None:
                    existing[field] = link[field]
    links = [link for link in links if link.get("from_id") and link.get("to_id")]

    border_routers: dict[tuple, dict[str, Any]] = {}
    for fragment in fragments:
        for entry in fragment.get("border_routers", []):
            ext = norm_ext(entry.get("ext_address"))
            if not ext:
                continue
            key = (entry.get("ext_pan_id"), ext)
            current_entry = border_routers.get(key)
            if current_entry is None:
                border_routers[key] = dict(entry)
            else:
                for field, value in entry.items():
                    if value is not None and current_entry.get(field) is None:
                        current_entry[field] = value
                services = set(current_entry.get("services") or []) | set(entry.get("services") or [])
                if services:
                    current_entry["services"] = sorted(services)

    return {
        "sources": sources,
        "networks": networks,
        "routers": routers,
        "children": children,
        "links": links,
        "stale_devices": stale_devices,
        "border_routers": list(border_routers.values()),
    }
