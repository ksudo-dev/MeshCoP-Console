"""Thread-only admission for normalized snapshots and historical views."""
from copy import deepcopy

from .providers.matter import MATTER_FIELDS


def _compatible(row):
    return (isinstance(row, dict) and row.get("kind") not in ("wifi_ap", "ap", "station")
            and row.get("role") not in ("station", "ap")
            and all(row.get(key, "thread") == "thread" for key in ("network_type", "transport", "network")))


def thread_snapshot(snapshot):
    safe = {k: deepcopy(snapshot[k]) for k in ("snapshot_id", "observed_at", "fixture_mode", "read_only")
            if k in snapshot}
    sources = safe["sources"] = [deepcopy(r) for r in snapshot.get("sources", []) if isinstance(r, dict)
                                 and r.get("provider") in ("matter_server", "gl_s200", "otbr", "mdns", "configuration")]
    observers = {s.get("id") for s in sources if s.get("provider") in ("gl_s200", "otbr", "mdns")}
    nodes = safe["matter"] = {"nodes": []}
    fields = MATTER_FIELDS | {"source_id", "id", "observed_at", "status"}
    for row in snapshot.get("matter", {}).get("nodes", []):
        if _compatible(row) and row.get("transport") == "thread":
            nodes["nodes"].append({k: deepcopy(v) for k, v in row.items() if k in fields})
    admitted = {r["id"] for r in nodes["nodes"] if r.get("id")}
    original = snapshot.get("thread", {})
    thread = safe["thread"] = {}
    for key in ("network", "networks"):
        if key in original:
            thread[key] = deepcopy(original[key])
    for kind in ("routers", "children", "stale_devices", "border_routers"):
        thread[kind] = [
            deepcopy(r) for r in original.get(kind, [])
            if _compatible(r) and (r.get("network_type") == "thread" or r.get("transport") == "thread"
                                   or r.get("source_id") in observers)
        ]
    ids = {r["id"] for k in ("routers", "children", "stale_devices") for r in thread[k] if r.get("id")}
    for kind in ("links", "routes"):
        thread[kind] = [
            deepcopy(r) for r in original.get(kind, [])
            if _compatible(r) and r.get("from_id") in ids and r.get("to_id") in ids
        ]
    safe["correlations"] = []
    for row in snapshot.get("correlations", []):
        if not isinstance(row, dict) or (row.get("matter_id") and row["matter_id"] not in admitted):
            continue
        if row.get("thread_id") and row["thread_id"] not in ids:
            continue
        clean = deepcopy(row)
        if "candidate_thread_ids" in row:
            clean["candidate_thread_ids"] = [i for i in row["candidate_thread_ids"] if i in ids]
        safe["correlations"].append(clean)
    if safe.get("fixture_mode") is False:
        _strip_labels(thread)
    return safe


def _strip_labels(thread):
    for kind in ("routers", "children", "stale_devices", "border_routers", "networks"):
        for row in thread.get(kind, []):
            for field in ("name", "hostname", "network_name", "addresses", "instance_name", "instance"):
                row.pop(field, None)
    thread.get("network", {}).pop("name", None)


def thread_incidents(incidents, snapshots):
    allowed = set()
    for snapshot in snapshots:
        allowed.update(r.get("id") for r in snapshot.get("sources", []))
        allowed.update(r.get("id") for r in snapshot.get("matter", {}).get("nodes", []))
        for kind in ("routers", "children", "stale_devices"):
            allowed.update(r.get("id") for r in snapshot.get("thread", {}).get(kind, []))
    return [deepcopy(r) for r in incidents if isinstance(r, dict) and r.get("subject_id")
            and r["subject_id"] in allowed and r.get("kind") in
            ("thread_parent_change", "matter_availability_failure", "source_offline")]
