"""GL-S200 live provider: GL.iNet JSON-RPC 2.0 ``otbr`` module.

Optional and degradable by design. The documented surface is
``POST /rpc`` with ``params ["<sid>", "otbr", "<method>", {...}]``. On
firmware 4.7 an empty sid may be refused with ``Access denied (-32000)``;
that maps to an ``access_denied`` source, never an exception. The dataset
(including NetworkKey/PSKc) is returned only through :meth:`fetch_dataset`
for the admin credential viewer; the snapshot translation path never
receives it.
"""
from __future__ import annotations

from typing import Any, Callable

from ..dataset import dataset_public_view, decode_dataset_tlvs
from ..models import norm_ext, optional_int, utc_now
from .gl_s200 import normalize_gl_snapshot
from .transport import TransportFailure, failure_fragment, http_json

SOURCE_ID = "gl-s200"
READ_METHODS = ("get_status", "get_network_data", "get_neighbor_list", "get_device_list", "get_leader_data", "get_bbr_status")

_STATE_ROLES = {0: "disabled", 1: "detached", 2: "child", 3: "router", 4: "leader"}


class GlRpcClient:
    def __init__(
        self,
        base_url: str,
        *,
        sid: str = "",
        timeout: float = 5.0,
        post: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.sid = sid or ""
        self.timeout = timeout
        self._post = post or http_json

    def call(self, method: str, args: dict[str, Any] | None = None) -> Any:
        payload = {
            "jsonrpc": "2.0",
            "id": "0",
            "method": "call",
            "params": [self.sid, "otbr", method, args or {}],
        }
        response = self._post(
            "POST",
            f"{self.base_url}/rpc",
            body=payload,
            headers={"glinet": "1"},
            timeout=self.timeout,
        )
        if not isinstance(response, dict):
            raise TransportFailure("malformed", "rpc_response_not_object")
        error = response.get("error")
        if error:
            message = str((error or {}).get("message", "")) if isinstance(error, dict) else str(error)
            code = (error or {}).get("code") if isinstance(error, dict) else None
            if code == -32000 or "access denied" in message.lower():
                raise TransportFailure("access_denied", "gl_rpc_access_denied")
            raise TransportFailure("malformed", f"gl_rpc_error:{message[:60]}")
        result = response.get("result")
        if (
            isinstance(result, list)
            and result
            and isinstance(result[0], int)
            and not isinstance(result[0], bool)
        ):
            # ubus-style replies arrive as [code, payload]; a bare list of
            # objects (e.g. a topology node list) is a payload in itself.
            for item in reversed(result):
                if isinstance(item, (dict, list)):
                    return item
            return {}
        return result if result is not None else {}

    # -- admin operations -------------------------------------------------

    def fetch_dataset(self) -> dict[str, Any] | None:
        status = self.call("get_status")
        return dataset_from_status(status)

    def list_joiners(self) -> list[dict[str, Any]]:
        result = self.call("get_joiner_list")
        rows = result.get("DeviceList") if isinstance(result, dict) else None
        joiners = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            joiners.append(
                {
                    "eui64": row.get("EUI64"),
                    "pskd": row.get("PSKd"),
                    "status": row.get("Status"),
                    "timeout": row.get("Timeout"),
                    "add_time": row.get("AddTime"),
                    "joined_time": row.get("JoinedTime"),
                }
            )
        return joiners

    def add_joiner(self, eui64: str, pskd: str, timeout: int) -> None:
        self.call("add_joiner", {"EUI64": eui64, "PSKd": pskd, "Timeout": timeout})

    def remove_joiner(self, eui64: str) -> None:
        self.call("remove_joiners", {"EUI64": eui64})


def dataset_from_status(status: Any) -> dict[str, Any] | None:
    """Extract the full dataset (credentials included) from get_status.

    Admin-channel only. The snapshot path uses :func:`dataset_public_view`.
    """
    if not isinstance(status, dict):
        return None
    network = status.get("Network") or {}
    dataset = decode_dataset_tlvs(network.get("ActiveDataset")) or {}
    merged = {
        "network_name": network.get("NetworkName") or dataset.get("network_name"),
        "channel": network.get("Channel") or dataset.get("channel"),
        "pan_id": network.get("PanId") or dataset.get("pan_id"),
        "ext_pan_id": network.get("ExtPanId") or dataset.get("ext_pan_id"),
        "network_key": network.get("NetworkKey") or dataset.get("network_key"),
        "pskc": network.get("PSKc") or dataset.get("pskc"),
        "commissioner_credential": network.get("Passphrase"),
        "mesh_local_prefix": dataset.get("mesh_local_prefix"),
        "active_timestamp": dataset.get("active_timestamp"),
    }
    prefixes = network.get("OnMeshPrefix") or []
    if not merged["mesh_local_prefix"] and prefixes:
        merged["mesh_local_prefix"] = prefixes[0]
    return {key: value for key, value in merged.items() if value is not None} or None


def _as_list(value: Any, *keys: str) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in keys:
            inner = value.get(key)
            if isinstance(inner, list):
                return inner
    return []


def _router_id_from_rloc(rloc16: Any) -> int | None:
    number = optional_int(rloc16)
    if number is None and isinstance(rloc16, str):
        try:
            number = int(rloc16, 16)
        except ValueError:
            number = None
    return (number >> 10) if number is not None else None


def translate_gl_rpc(results: dict[str, Any], observed_at: str) -> dict[str, Any]:
    """Translate raw otbr RPC results into the internal GL payload shape.

    Deliberately drops NetworkKey/PSKc/Passphrase: the returned payload feeds
    :func:`normalize_gl_snapshot`, which builds snapshots and history.
    """
    status = results.get("get_status") or {}
    network_raw = status.get("Network") or {}
    rcp = status.get("RCP") or {}
    leader = (results.get("get_leader_data") or {}).get("LeaderData") or network_raw.get("LeaderData") or {}
    dataset_public = dataset_public_view(decode_dataset_tlvs(network_raw.get("ActiveDataset")))
    ext_pan = network_raw.get("ExtPanId") or dataset_public.get("ext_pan_id")
    network = {
        "id": f"net-{ext_pan}" if ext_pan else "unknown",
        "name": network_raw.get("NetworkName") or dataset_public.get("network_name") or "unknown",
        "partition_id": leader.get("PartitionId"),
        "channel": network_raw.get("Channel") or dataset_public.get("channel"),
        "pan_id": network_raw.get("PanId") or dataset_public.get("pan_id"),
        "ext_pan_id": ext_pan,
        "role": _STATE_ROLES.get(rcp.get("State"), "unknown"),
        "leader_router_id": leader.get("LeaderRouterId"),
        "on_mesh_prefixes": list(network_raw.get("OnMeshPrefix") or []),
        "external_routes": [],
    }

    devices = {}
    for row in _as_list(results.get("get_device_list"), "DeviceList"):
        if isinstance(row, dict):
            ext = norm_ext(row.get("ExtAddress"))
            if ext:
                devices[ext] = row

    routers: list[dict[str, Any]] = []
    children: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    seen_children: set[str] = set()
    for node in _as_list(results.get("get_network_data"), "NetworkData", "Topology", "Nodes"):
        if not isinstance(node, dict):
            continue
        ext = norm_ext(node.get("ExtAddress"))
        router_id = _router_id_from_rloc(node.get("Rloc16"))
        if ext and router_id is not None:
            device = devices.get(ext, {})
            routers.append(
                {
                    "router_id": router_id,
                    "rloc16": node.get("Rloc16"),
                    "ext_address": ext,
                    "role": "leader" if node.get("IsLeader") else "router",
                    "name": node.get("Name") or device.get("Name"),
                    "is_border_router": bool(node.get("IsBorderRouter")),
                    "version": node.get("Version") or device.get("Version"),
                }
            )
        for neighbor in _as_list(node.get("NeighborRouterTable"), "Neighbors"):
            if not isinstance(neighbor, dict) or not ext:
                continue
            other = norm_ext(neighbor.get("ExtAddress"))
            if other:
                links.append(
                    {
                        "from_ext": ext,
                        "to_ext": other,
                        "rssi_mean": neighbor.get("AvgRssi"),
                        "rssi_last": neighbor.get("LastRssi"),
                        "link_margin": neighbor.get("LinkMargin"),
                        "frame_error_rate": neighbor.get("FrameErrorRate"),
                        "message_error_rate": neighbor.get("MessageErrorRate"),
                        "observed_at": observed_at,
                    }
                )
        for child in _as_list(node.get("ChildTable"), "Children"):
            if not isinstance(child, dict):
                continue
            child_ext = norm_ext(child.get("ExtAddress"))
            if not child_ext or child_ext in seen_children:
                continue
            seen_children.add(child_ext)
            child_rloc = child.get("Rloc16")
            child_number = optional_int(child_rloc)
            if child_number is None and isinstance(child_rloc, str):
                try:
                    child_number = int(child_rloc, 16)
                except ValueError:
                    child_number = None
            children.append(
                {
                    "child_id": (child_number & 0x3FF) if child_number is not None else len(children) + 1,
                    "rloc16": child_rloc,
                    "ext_address": child_ext,
                    "parent_router_id": router_id if router_id is not None else ((child_number >> 10) if child_number is not None else None),
                    "mode": child.get("DeviceType") or "unknown",
                    "age": child.get("Age"),
                    "link_quality_in": None,
                    "rssi_mean": child.get("AvgRssi"),
                    "rssi_last": child.get("LastRssi"),
                    "link_margin": child.get("LinkMargin"),
                    "name": child.get("Name"),
                    "is_border_router": bool(child.get("IsBorderRouter")),
                }
            )

    neighbor_list = results.get("get_neighbor_list") or {}
    self_ext = norm_ext(rcp.get("ExtAddress"))
    for neighbor in _as_list(neighbor_list, "NeighborList"):
        if not isinstance(neighbor, dict) or not self_ext:
            continue
        other = norm_ext(neighbor.get("ExtAddress"))
        if other:
            links.append(
                {
                    "from_ext": self_ext,
                    "to_ext": other,
                    "rssi_mean": neighbor.get("AvgRssi"),
                    "rssi_last": neighbor.get("LastRssi"),
                    "link_quality_in": neighbor.get("LinkQualityIn"),
                    "observed_at": observed_at,
                }
            )

    bbr = results.get("get_bbr_status") or {}
    capabilities = {
        "router_table": bool(routers),
        "child_table": True,
        "neighbor_table": True,
        "route_table": False,
        "srp_server": any(bool((devices.get(ext) or {}).get("IsActiveSrpServer")) for ext in devices),
        "backbone_router": bool(bbr.get("Enable")),
        "nat64": any(bool((devices.get(ext) or {}).get("IsActiveNat64Translator")) for ext in devices),
        "buffer_info": False,
    }
    payload = {
        "observed_at": observed_at,
        "firmware": status.get("OTBRVersion") or "unknown",
        "thread_version": status.get("ThreadVersion") or "unknown",
        "network": network,
        "capabilities": capabilities,
        "routers": routers,
        "children": children,
        "routes": [],
        "_devices": devices,
    }
    return {"payload": payload, "links": links, "devices": devices}


def fetch_gl_fragment(client: GlRpcClient, *, source_id: str = SOURCE_ID) -> dict[str, Any]:
    """Poll the S200 and return a normalized fragment (never raises)."""
    observed_at = utc_now()
    results: dict[str, Any] = {}
    failures: list[str] = []
    for method in READ_METHODS:
        try:
            results[method] = client.call(method)
        except TransportFailure as failure:
            if failure.status == "access_denied":
                return failure_fragment(
                    source_id, "gl_s200", failure,
                    source_method="jsonrpc:/rpc otbr", observer_id="gl-s200",
                )
            failures.append(f"{method}:{failure.detail}")
    if "get_status" not in results:
        failure = TransportFailure("offline", "; ".join(failures) or "no_response")
        return failure_fragment(
            source_id, "gl_s200", failure,
            source_method="jsonrpc:/rpc otbr", observer_id="gl-s200",
        )
    translated = translate_gl_rpc(results, observed_at)
    fragment = normalize_gl_snapshot(
        translated["payload"], source_id=source_id, stale_after_seconds=300
    )
    # Carry link/device evidence alongside the allowlisted normalized rows.
    fragment["links"] = translated["links"]
    devices = translated["devices"]
    for row in fragment["routers"] + fragment["children"]:
        device = devices.get(row.get("ext_address") or "")
        if device:
            if device.get("Name"):
                row["name"] = device["Name"]
            if device.get("VendorName"):
                row["vendor"] = device["VendorName"]
            if device.get("ProductName"):
                row["model"] = device["ProductName"]
            row["is_online"] = device.get("IsOnline")
            row["last_seen"] = device.get("LastUpdate") or device.get("AddTime")
    fragment["source"]["source_method"] = "jsonrpc:/rpc otbr"
    fragment["source"]["observer_id"] = "gl-s200"
    if failures:
        fragment["source"]["status"] = "partial"
        fragment["source"]["detail"] = "; ".join(failures)
    return fragment
