"""Thread-only admission for normalized snapshots and historical views."""
from copy import deepcopy


def thread_snapshot(snapshot):
    safe = deepcopy(snapshot)
    matter = safe.setdefault("matter", {})
    original = matter.get("nodes", [])
    matter["nodes"] = [r for r in original if r.get("transport") == "thread"]
    admitted = {r.get("id") for r in matter["nodes"]}
    safe["correlations"] = [
        r for r in safe.get("correlations", [])
        if not r.get("matter_id") or r["matter_id"] in admitted
    ]
    thread = safe.setdefault("thread", {})
    for kind in ("routers", "children", "stale_devices", "border_routers"):
        thread[kind] = [
            r for r in thread.get(kind, [])
            if r.get("network_type", "thread") == "thread"
            and r.get("transport", "thread") == "thread"
        ]
    ids = {r.get("id") for k in ("routers", "children", "stale_devices") for r in thread[k]}
    for kind in ("links", "routes"):
        thread[kind] = [
            r for r in thread.get(kind, [])
            if r.get("network", "thread") == "thread"
            and r.get("from_id") in ids and r.get("to_id") in ids
        ]
    return safe


def thread_incidents(incidents, snapshots):
    allowed = set()
    for snapshot in snapshots:
        allowed.update(r.get("id") for r in snapshot.get("sources", []))
        allowed.update(r.get("id") for r in snapshot.get("matter", {}).get("nodes", []))
        for kind in ("routers", "children", "stale_devices"):
            allowed.update(r.get("id") for r in snapshot.get("thread", {}).get(kind, []))
    return [deepcopy(r) for r in incidents if r.get("subject_id") in allowed]
