"""OpenThread Border Router (ot-br-posix) REST provider.

Normal polling reads only node info. Explicit admin dataset reads use
``GET /node/dataset/active``. Reads node info
(``GET /api/node`` / ``GET /node``) and diagnostics (``GET /api/diagnostics``
/ ``GET /diagnostics``) from a configured OTBR base URL. Every endpoint is
best-effort: the REST surface varies by build, so missing endpoints degrade
the source to ``partial`` instead of failing it. The full dataset is exposed
only through :meth:`OtbrClient.fetch_dataset` for the admin viewer; the
snapshot fragment carries the public subset.
"""
from __future__ import annotations

from typing import Any, Callable

from ..dataset import dataset_public_view, decode_dataset_tlvs
from ..models import norm_ext, observation_source, optional_int, utc_now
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

    def fetch_diagnostics(self) -> Any:
        return self._try_get("/api/diagnostics", "/diagnostics")


def _rows_from_diagnostics(raw: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Best-effort extraction of router/child/link rows from diagnostics.

    The ot-br-posix diagnostics payload shape differs between builds; this
    walks the structure looking for recognizable node objects instead of
    assuming one exact schema, and returns empty lists when nothing matches.
    """
    routers: list[dict[str, Any]] = []
    children: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    seen: set[str] = set()

    def visit(node: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, list):
            for item in node:
                visit(item, depth + 1)
            return
        if not isinstance(node, dict):
            return
        ext = norm_ext(node.get("ExtAddress") or node.get("extAddress") or node.get("ExtMacAddress"))
        rloc = node.get("Rloc16") or node.get("rloc16")
        if ext and rloc is not None and ext not in seen:
            seen.add(ext)
            number = optional_int(rloc)
            if number is None and isinstance(rloc, str):
                try:
                    number = int(rloc, 16)
                except ValueError:
                    number = None
            if number is not None:
                if node.get("IsChild"):
                    children.append(
                        {
                            "id": f"child-{number & 0x3FF}-{ext}",
                            "child_id": number & 0x3FF,
                            "rloc16": rloc,
                            "ext_address": ext,
                            "parent_id": f"router-{number >> 10}",
                            "mode": str(node.get("Mode") or "unknown"),
                            "sleepy": "r" not in str(node.get("Mode") or "").lower(),
                            "timeout": optional_int(node.get("Timeout")),
                            "age": optional_int(node.get("Age")),
                            "link_quality_in": optional_int(node.get("LinkQualityIn")),
                            "rssi_mean": node.get("AvgRssi"),
                            "rssi_last": node.get("LastRssi"),
                            "link_margin": node.get("LinkMargin"),
                            "name": node.get("Name"),
                            "source_id": SOURCE_ID,
                            "status": "ok",
                        }
                    )
                elif not node.get("IsChild"):
                    routers.append(
                        {
                            "id": f"router-{number >> 10}",
                            "router_id": number >> 10,
                            "rloc16": rloc,
                            "ext_address": ext,
                            "role": "leader" if node.get("IsLeader") else "router",
                            "name": node.get("Name"),
                            "is_border_router": bool(node.get("IsBorderRouter")),
                            "source_id": SOURCE_ID,
                            "status": "ok",
                        }
                    )
        for value in node.values():
            visit(value, depth + 1)

    visit(raw)
    return routers, children, links


def fetch_otbr_fragment(client: OtbrClient, *, source_id: str = SOURCE_ID) -> dict[str, Any]:
    observed_at = utc_now()
    problems: list[str] = []
    dataset = None
    node_info: dict[str, Any] = {}
    diagnostics = None
    try:
        node_info = client.fetch_node_info()
    except TransportFailure as failure:
        problems.append(f"node:{failure.detail}")
    problems.append("diagnostics:unsupported_passive_collection")
    if dataset is None and not node_info and diagnostics is None:
        failure = TransportFailure("offline", "; ".join(problems) or "no_response")
        return failure_fragment(source_id, "otbr", failure, source_method="rest:/api", observer_id="otbr")

    public = dataset_public_view(dataset)
    network: dict[str, Any] = {}
    if public:
        network = {
            "id": f"net-{public['ext_pan_id']}" if public.get("ext_pan_id") else "unknown",
            "name": public.get("network_name") or "unknown",
            "ext_pan_id": public.get("ext_pan_id"),
            "channel": public.get("channel"),
            "pan_id": public.get("pan_id"),
            "active_timestamp": public.get("active_timestamp"),
            "mesh_local_prefix": public.get("mesh_local_prefix"),
            "source_id": source_id,
        }
    state = str(node_info.get("State") or node_info.get("state") or "").lower()
    if state:
        network.setdefault("role", state)
    leader = node_info.get("LeaderData") or {}
    if isinstance(leader, dict) and leader.get("LeaderRouterId") is not None:
        network.setdefault("leader_router_id", leader.get("LeaderRouterId"))
        network.setdefault("partition_id", leader.get("PartitionId"))

    routers, children, links = [], [], []
    ext = norm_ext(node_info.get("extAddress") or node_info.get("ExtAddress"))
    pan = node_info.get("extPanId") or node_info.get("ExtPanId")
    scope = f"net-{str(pan).lower()}" if pan else None
    if pan:
        network.update({"id": scope, "ext_pan_id": pan})
    if ext:
        routers.append({"id": f"otbr-{ext.replace(':', '')}", "ext_address": ext,
                        "network_id": scope, "network_type": "thread",
                        "role": node_info.get("role") or state or "unknown",
                        "rloc16": node_info.get("rloc16"),
                        "router_id": node_info.get("routerId"),
                        "is_border_router": True, "status": "unknown",
                        "source_id": source_id})
    for row in routers + children:
        row["observed_at"] = observed_at
    status = "partial" if problems else "ok"
    source = observation_source(
        source_id=source_id,
        provider="otbr",
        status=status,
        observer_id="otbr",
        source_method="rest:/api/node,/node",
        detail="; ".join(problems) if problems else None,
        capabilities={"dataset": dataset is not None, "diagnostics": diagnostics is not None},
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
