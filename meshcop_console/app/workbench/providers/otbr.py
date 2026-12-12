"""OpenThread Border Router (ot-br-posix) REST provider.

Routine polling only reads node info. The explicit admin viewer is the
only caller for GET /node/dataset/active.
"""
from __future__ import annotations

from typing import Any, Callable

from ..dataset import decode_dataset_tlvs
from ..models import ext_hex, norm_ext, observation_source, utc_now
from .transport import TransportFailure, failure_fragment, http_json

SOURCE_ID = "otbr"


def _unwrap(value: Any) -> Any:
    if isinstance(value, dict) and "result" in value:
        return value["result"]
    return value


class OtbrClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        get: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._get = get or http_json

    def _try_get(self, *paths: str) -> Any:
        last: TransportFailure | None = None
        for path in paths:
            try:
                return _unwrap(self._get("GET", f"{self.base_url}{path}", timeout=self.timeout))
            except TransportFailure as failure:
                last = failure
        if last is not None:
            raise last
        return None

    def fetch_dataset(self) -> dict[str, Any] | None:
        raw = self._try_get("/node/dataset/active")
        if isinstance(raw, str):
            return decode_dataset_tlvs(raw)
        if isinstance(raw, dict):
            for key in ("ActiveDataset", "active_dataset", "dataset", "tlvs"):
                if isinstance(raw.get(key), str):
                    decoded = decode_dataset_tlvs(raw[key])
                    if decoded:
                        return decoded
            # Some builds return decoded fields instead of TLV hex.
            return {
                "network_name": raw.get("NetworkName"),
                "channel": raw.get("Channel"),
                "pan_id": raw.get("PanId"),
                "ext_pan_id": raw.get("ExtPanId"),
                "network_key": raw.get("NetworkKey"),
                "pskc": raw.get("PSKc"),
                "mesh_local_prefix": raw.get("MeshLocalPrefix"),
            }
        return None

    def fetch_node_info(self) -> dict[str, Any]:
        raw = self._try_get("/api/node", "/node")
        if isinstance(raw, dict) and isinstance(raw.get("data"), dict):
            raw = raw["data"].get("attributes", {})
        return raw if isinstance(raw, dict) else {}


def fetch_otbr_fragment(client: OtbrClient, *, source_id: str = SOURCE_ID) -> dict[str, Any]:
    observed_at = utc_now()
    try:
        node_info = client.fetch_node_info()
        if not node_info:
            raise TransportFailure("unsupported", "node_info_unavailable")
    except TransportFailure as failure:
        return failure_fragment(source_id, "otbr", failure, source_method="rest:/api/node,/node", observer_id="otbr")

    state = node_info.get("role") or node_info.get("State") or node_info.get("state")
    network = {"source_id": source_id, "role": state or "unknown"}
    leader = node_info.get("leaderData") or node_info.get("LeaderData")
    if isinstance(leader, dict):
        network["leader_router_id"] = leader.get("leaderRouterId", leader.get("LeaderRouterId"))
        network["partition_id"] = leader.get("partitionId", leader.get("PartitionId"))

    routers, children, links = [], [], []
    ext = norm_ext(node_info.get("extAddress") or node_info.get("ExtAddress"))
    pan = ext_hex(node_info.get("extPanId") or node_info.get("ExtPanId"))
    scope = f"net-{pan}" if pan else None
    if pan:
        network.update({"id": scope, "ext_pan_id": pan})
    if ext:
        routers.append({"id": f"otbr-{ext.replace(':', '')}", "ext_address": ext,
                        "network_id": scope, "network_type": "thread",
                        "role": node_info.get("role") or state or "unknown",
                        "rloc16": node_info.get("rloc16", node_info.get("Rloc16")),
                        "router_id": node_info.get("routerId"),
                        "is_border_router": True, "status": "unknown",
                        "source_id": source_id})
    for row in routers + children:
        row["observed_at"] = observed_at
    source = observation_source(
        source_id=source_id,
        provider="otbr",
        status="partial",
        observer_id="otbr",
        source_method="rest:/api/node,/node",
        detail="Node inventory only. Passive neighbor diagnostics unavailable.",
        capabilities={"node": True, "dataset": False, "diagnostics": False},
        observed_at=observed_at,
        received_at=observed_at,
    )
    return {
        "source": source,
        "network": network,
        "routers": routers,
        "children": children,
        "routes": [],
        "links": links,
        "border_routers": [],
    }
