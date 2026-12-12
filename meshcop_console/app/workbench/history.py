from __future__ import annotations

from .scope import thread_snapshot, thread_incidents
from copy import deepcopy
from typing import Any


class SnapshotHistory:
    def __init__(self, retention: int = 48) -> None:
        self.retention = max(2, retention)
        self._snapshots: list[dict[str, Any]] = []
        self._incidents: list[dict[str, Any]] = []

    @property
    def snapshots(self) -> list[dict[str, Any]]:
        return deepcopy(self._snapshots)

    @property
    def incidents(self) -> list[dict[str, Any]]:
        return thread_incidents(self._incidents, self._snapshots)

    def add(self, snapshot: dict[str, Any]) -> list[dict[str, Any]]:
        snapshot = thread_snapshot(snapshot)
        previous = self._snapshots[-1] if self._snapshots else None
        created = diff_snapshots(previous, snapshot) if previous else []
        self._snapshots.append(deepcopy(snapshot))
        self._snapshots = self._snapshots[-self.retention :]
        self._incidents.extend(created)
        self._incidents = self._incidents[-self.retention * 8 :]
        return deepcopy(created)

    def serialize(self) -> dict[str, Any]:
        return {
            "retention": self.retention,
            "snapshots": self.snapshots,
            "incidents": self.incidents,
        }

    @classmethod
    def restore(cls, data: Any, default_retention: int = 48) -> "SnapshotHistory":
        if not isinstance(data, dict):
            return cls(default_retention)
        history = cls(min(336, default_retention))
        snapshots = data.get("snapshots")
        incidents = data.get("incidents")
        if isinstance(snapshots, list):
            history._snapshots = [thread_snapshot(s) for s in snapshots[-history.retention :] if isinstance(s, dict)]
        if isinstance(incidents, list):
            history._incidents = thread_incidents(incidents[-history.retention * 8 :], history._snapshots)
        return history


def _index(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(row.get("id")): row for row in rows if row.get("id") is not None}


def diff_snapshots(
    previous: dict[str, Any] | None, current: dict[str, Any]
) -> list[dict[str, Any]]:
    if not previous:
        return []
    observed_at = current.get("observed_at")
    snapshot_id = current.get("snapshot_id")
    incidents: list[dict[str, Any]] = []

    old_children = _index(previous.get("thread", {}).get("children", []))
    new_children = _index(current.get("thread", {}).get("children", []))
    for child_id, child in new_children.items():
        old = old_children.get(child_id)
        if (old and old.get("parent_id") and child.get("parent_id")
                and old.get("network_id") == child.get("network_id")
                and old.get("parent_id") != child.get("parent_id")):
            incidents.append(
                {
                    "id": f"{snapshot_id}-parent-{child_id}",
                    "kind": "thread_parent_change",
                    "severity": "warning",
                    "observed_at": observed_at,
                    "subject_id": child_id,
                    "summary": "Thread child changed parent",
                    "before": old.get("parent_id"),
                    "after": child.get("parent_id"),
                    "confidence": "observed",
                    "source_id": child.get("source_id"),
                }
            )

    old_matter = _index(previous.get("matter", {}).get("nodes", []))
    new_matter = _index(current.get("matter", {}).get("nodes", []))
    for matter_id, node in new_matter.items():
        old = old_matter.get(matter_id)
        if not old or node.get("endpoint", 0) != 0:
            continue
        if any(old.get(k) != node.get(k) for k in ("epoch", "fabric_index", "thread_network_id", "thread_ext_address")):
            continue
        if old.get("available") is True and node.get("available") is False:
            incidents.append(
                {
                    "id": f"{snapshot_id}-matter-{matter_id}",
                    "kind": "matter_availability_failure",
                    "severity": "error",
                    "observed_at": observed_at,
                    "subject_id": matter_id,
                    "summary": "Matter node became unavailable",
                    "before": "available",
                    "after": "unavailable",
                    "confidence": "observed",
                    "source_id": node.get("source_id"),
                }
            )

    old_sources = _index(previous.get("sources", []))
    new_sources = _index(current.get("sources", []))
    for source_id, source in new_sources.items():
        old = old_sources.get(source_id)
        if old and old.get("status") != "offline" and source.get("status") == "offline":
            incidents.append(
                {
                    "id": f"{snapshot_id}-source-{source_id}",
                    "kind": "source_offline",
                    "severity": "error",
                    "observed_at": observed_at,
                    "subject_id": source_id,
                    "summary": "Evidence source went offline",
                    "before": old.get("status"),
                    "after": "offline",
                    "confidence": "observed",
                    "source_id": source_id,
                }
            )
    return incidents
