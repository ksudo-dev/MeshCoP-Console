"""Matter Server live provider: minimal WebSocket client + normalizers.

The Matter Server (python-matter-server and the wire-compatible matter.js
server) exposes a JSON command API over one WebSocket: the client sends
``{"message_id": ..., "command": ..., "args": {...}}`` and the server
replies with the same ``message_id`` and a ``result`` (or ``error_code``).
Stdlib has no WebSocket client, so the small RFC 6455 client below covers
exactly what this protocol needs: one request/response exchange per
connection, text frames, ping/pong, and a hard timeout.

Read commands used: ``get_nodes``, ``get_thread_border_routers``,
``get_network_topology``, ``get_thread_diagnostics``. Response shapes vary
between server generations, so the normalizers accept the documented field
aliases (snake_case and camelCase) and degrade to partial data rather than
failing. Commissioning commands live on the same client but are only
invoked from the admin service.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import struct
from typing import Any, Callable
from urllib.parse import urlsplit

from ..models import ext_hex, norm_ext, observation_source, optional_int, utc_now
from .matter import normalize_matter_snapshot
from .transport import TransportFailure, failure_fragment

SOURCE_ID = "matter-server"

_ROLE_BY_ENUM = {
    2: ("child", True),
    3: ("child", False),
    4: ("reed", False),
    5: ("router", False),
    6: ("leader", False),
}


# ---------------------------------------------------------------------------
# Minimal WebSocket client (RFC 6455, client side)
# ---------------------------------------------------------------------------

class WsConnection:
    def __init__(self, sock: Any) -> None:
        self.sock = sock
        self._buffer = b""

    def _read_exact(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self.sock.recv(262144)
            if not chunk:
                raise TransportFailure("offline", "ws_closed")
            self._buffer += chunk
        out, self._buffer = self._buffer[:count], self._buffer[count:]
        return out

    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self._buffer:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise TransportFailure("offline", "ws_closed")
            self._buffer += chunk
        end = self._buffer.index(marker) + len(marker)
        out, self._buffer = self._buffer[:end], self._buffer[end:]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode()
        mask = os.urandom(4)
        header = bytearray([0x81])
        if len(payload) < 126:
            header.append(0x80 | len(payload))
        elif len(payload) < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", len(payload))
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", len(payload))
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + mask + masked)

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask + masked)

    def recv_text(self) -> str:
        message = b""
        while True:
            first, second = self._read_exact(2)
            fin, opcode = first & 0x80, first & 0x0F
            length = second & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            if second & 0x80:
                mask = self._read_exact(4)
                payload = bytes(
                    byte ^ mask[index % 4]
                    for index, byte in enumerate(self._read_exact(length))
                )
            else:
                payload = self._read_exact(length)
            if opcode == 9:
                self._send_pong(payload)
                continue
            if opcode == 8:
                raise TransportFailure("offline", "ws_closed_by_server")
            if opcode in (0, 1, 2):
                message += payload
                if fin:
                    return message.decode("utf-8", "replace")


def ws_connect(url: str, timeout: float, sock_factory: Callable[..., Any] | None = None) -> WsConnection:
    parts = urlsplit(url)
    if parts.scheme not in ("ws", "wss"):
        raise TransportFailure("malformed", "matter_url_not_websocket")
    host = parts.hostname or "localhost"
    port = parts.port or (443 if parts.scheme == "wss" else 80)
    path = parts.path or "/ws"
    factory = sock_factory or socket.create_connection
    try:
        raw = factory((host, port), timeout=timeout)
    except (TimeoutError, socket.timeout) as error:
        raise TransportFailure("timeout", "timeout") from error
    except OSError as error:
        raise TransportFailure("offline", f"unreachable:{type(error).__name__}") from error
    if parts.scheme == "wss":
        import ssl

        try:
            raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        except OSError as error:
            raise TransportFailure("offline", f"tls:{type(error).__name__}") from error
    raw.settimeout(timeout)
    connection = WsConnection(raw)
    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    raw.sendall(request.encode())
    header = connection._read_until(b"\r\n\r\n")
    if b" 101 " not in header.split(b"\r\n", 1)[0]:
        raise TransportFailure("offline", "ws_handshake_failed")
    return connection


class MatterServerClient:
    def __init__(
        self,
        url: str,
        *,
        timeout: float = 8.0,
        sock_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.url = url
        self.timeout = timeout
        self.sock_factory = sock_factory
        self._counter = 0

    def command(self, command: str, args: dict[str, Any] | None = None) -> Any:
        self._counter += 1
        message_id = f"mcc-{self._counter}"
        connection = ws_connect(self.url, self.timeout, self.sock_factory)
        try:
            connection.send_text(
                json.dumps({"message_id": message_id, "command": command, "args": args or {}})
            )
            while True:
                raw = connection.recv_text()
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("message_id") != message_id:
                    continue  # server_info banner and events are skipped
                if message.get("error_code") is not None:
                    raise TransportFailure(
                        "malformed", f"matter_error:{message.get('error_code')}"
                    )
                if "result" in message:
                    return message["result"]
        except (TimeoutError, socket.timeout) as error:
            raise TransportFailure("timeout", "timeout") from error
        finally:
            try:
                connection.sock.close()
            except Exception:  # noqa: BLE001 - cleanup only
                pass

    # -- admin operations -------------------------------------------------

    def open_commissioning_window(self, node_id: int, timeout_seconds: int = 300) -> Any:
        return self.command(
            "open_commissioning_window",
            {"node_id": node_id, "timeout": timeout_seconds, "iteration": 1000, "option": 1},
        )

    def commission_with_code(self, code: str) -> Any:
        return self.command("commission_with_code", {"code": code, "network_only": False})


# ---------------------------------------------------------------------------
# Normalizers (tolerant of server-generation field aliases)
# ---------------------------------------------------------------------------

def _pick(row: dict[str, Any], *names: str) -> Any:
    lowered = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _attr(attributes: dict[str, Any], endpoint: int, cluster: int, attribute: int) -> Any:
    for key in (
        f"{endpoint}/{cluster}/{attribute}",
        f"{endpoint}/{cluster}/0x{attribute:x}",
    ):
        if key in attributes:
            return attributes[key]
    return None


def _topology_rows_from_diag(
    *,
    ext: str,
    role_enum: Any,
    rloc16: Any,
    neighbors: Any,
    routes: Any,
    observed_at: str,
    network_id: str | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Build one topology row plus link rows from one node's diagnostics."""
    links: list[dict[str, Any]] = []
    for neighbor in neighbors or []:
        if not isinstance(neighbor, dict):
            continue
        other = norm_ext(_pick(neighbor, "extAddress", "ext_address", "ExtAddress"))
        if not other:
            continue
        links.append(
            {
                "from_ext": ext,
                "to_ext": other,
                "rssi_mean": _pick(neighbor, "averageRssi", "average_rssi"),
                "rssi_last": _pick(neighbor, "lastRssi", "last_rssi"),
                "lqi": _pick(neighbor, "lqi"),
                "frame_error_rate": _pick(neighbor, "frameErrorRate", "frame_error_rate"),
                "message_error_rate": _pick(neighbor, "messageErrorRate", "message_error_rate"),
                "is_child": bool(_pick(neighbor, "isChild", "is_child")),
                "observed_at": observed_at,
            }
        )
    route_by_ext: dict[str, dict[str, Any]] = {}
    for route in routes or []:
        if not isinstance(route, dict):
            continue
        other = norm_ext(_pick(route, "extAddress", "ext_address", "ExtAddress"))
        if other:
            route_by_ext[other] = route
    for link in links:
        route = route_by_ext.get(link["to_ext"])
        if route:
            link["path_cost"] = _pick(route, "pathCost", "path_cost")
            link["lqi_in"] = _pick(route, "lqiIn", "lqi_in")
            link["lqi_out"] = _pick(route, "lqiOut", "lqi_out")

    role_name, sleepy = _ROLE_BY_ENUM.get(optional_int(role_enum) or -1, ("unknown", False))
    number = optional_int(rloc16)
    if role_name in ("leader", "router", "reed"):
        row = {
            "id": f"router-{number >> 10}" if number is not None else f"node-{ext.replace(':', '')}",
            "router_id": (number >> 10) if number is not None else None,
            "rloc16": rloc16,
            "ext_address": ext,
            "role": role_name,
            "source_id": SOURCE_ID,
            "observed_at": observed_at,
            "status": "ok",
        }
        return row, [], links
    if role_name == "child":
        row = {
            "id": f"child-{number & 0x3FF}-{ext}" if number is not None else f"node-{ext.replace(':', '')}",
            "child_id": (number & 0x3FF) if number is not None else None,
            "rloc16": rloc16,
            "ext_address": ext,
            "parent_id": None,
            "mode": "sleepy" if sleepy else "end_device",
            "sleepy": sleepy,
            "source_id": SOURCE_ID,
            "observed_at": observed_at,
            "status": "ok",
        }
        return None, [row], links
    return None, [], links


def normalize_nodes_result(result: Any, observed_at: str, graph: Any = None) -> dict[str, Any]:
    """Normalize a get_nodes result into matter nodes + thread topology."""
    matter_payload_nodes: list[dict[str, Any]] = []
    routers: list[dict[str, Any]] = []
    children: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    network: dict[str, Any] = {}
    entries = result if isinstance(result, list) else []
    if isinstance(result, dict):
        entries = result.get("nodes") or []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        attributes = entry.get("attributes") or {}
        if not isinstance(attributes, dict):
            attributes = {}
        node_id = _pick(entry, "node_id", "nodeId", "id")
        if node_id is None:
            continue
        graph_nodes = graph.get("nodes", []) if isinstance(graph, dict) else []
        evidence = next((r for r in graph_nodes if str(r.get("node_id")) == str(node_id) and r.get("network_type") == "thread"), {})
        ext = norm_ext(_attr(attributes, 0, 53, 63)) or norm_ext(evidence.get("ext_address"))
        ext_pan = _attr(attributes, 0, 53, 4) or evidence.get("ext_pan_id")
        network_id = f"net-{ext_hex(ext_pan)}" if ext_pan is not None else None
        if ext_pan is not None and not network:
            network = {
                "id": network_id,
                "name": _attr(attributes, 0, 53, 2) or "unknown",
                "ext_pan_id": ext_hex(ext_pan),
                "channel": _attr(attributes, 0, 53, 0),
                "source_id": SOURCE_ID,
            }
        vendor_name = _attr(attributes, 0, 40, 1)
        product_name = _attr(attributes, 0, 40, 3)
        label = _attr(attributes, 0, 40, 5)
        endpoint_start = len(matter_payload_nodes)
        matter_payload_nodes.append(
            {
                "node_id": str(node_id),
                "endpoint": 0,
                "fabric_index": _pick(entry, "fabric_index", "fabricIndex"),
                "available": _pick(entry, "available"),
                "commissioning_state": "commissioned",
                "vendor_id": _attr(attributes, 0, 40, 2),
                "product_id": _attr(attributes, 0, 40, 4),
                "software_version": _attr(attributes, 0, 40, 10),
                "device_type": product_name or "matter_node",
                "transport": "thread" if evidence or any(str(k).startswith("0/53/") for k in attributes) else "unknown",
                "thread_network_id": network_id,
                "thread_ext_address": ext,
                "ha_name": label or product_name or vendor_name or f"Node {node_id}",
                "clusters": [],
                "attribute_errors": [],
                "diagnostics": {str(a): _attr(attributes, 0, 53, a) for a in range(9, 63) if isinstance(_attr(attributes, 0, 53, a), (int, float, bool))},
            }
        )
        endpoints = sorted({int(str(k).split("/")[0]) for k in attributes if str(k).split("/")[0].isdigit()} | {0})
        root_row = matter_payload_nodes[endpoint_start]
        for endpoint in endpoints:
            if endpoint:
                matter_payload_nodes.append({**root_row, "endpoint": endpoint,
                    "endpoint_parent": entry.get("endpoint_parents", {}).get(str(endpoint)),
                    "bridge_parent_node_id": str(node_id) if evidence.get("is_bridge") else None})
        if ext:
            row, kids, node_links = _topology_rows_from_diag(
                ext=ext,
                role_enum=_attr(attributes, 0, 53, 1),
                rloc16=_attr(attributes, 0, 53, 64),
                neighbors=_attr(attributes, 0, 53, 7),
                routes=_attr(attributes, 0, 53, 8),
                observed_at=observed_at,
                network_id=network_id,
            )
            for item in ([row] if row else []) + kids:
                item["network_id"] = network_id
                item["is_online"] = _pick(entry, "available")
                item["status"] = "offline" if item["is_online"] is False else "unknown"
            for link in node_links:
                link["network_id"] = network_id
            if row:
                routers.append(row)
            children.extend(kids)
            links.extend(node_links)
    matter = normalize_matter_snapshot(
        {"observed_at": observed_at, "nodes": matter_payload_nodes}, source_id=SOURCE_ID
    )
    return {"matter": matter, "routers": routers, "children": children, "links": links, "network": network}


def normalize_border_routers_result(result: Any, observed_at: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    routers: list[dict[str, Any]] = []
    border_routers: list[dict[str, Any]] = []
    entries = result if isinstance(result, list) else []
    if isinstance(result, dict):
        entries = result.get("border_routers") or result.get("borderRouters") or []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ext = norm_ext(_pick(entry, "extAddress", "ext_address", "extendedAddress", "xa"))
        if not ext:
            continue
        name = _pick(entry, "instanceName", "instance_name", "name", "hostname")
        border_routers.append(
            {
                "ext_address": ext,
                "ext_hex": ext.replace(":", ""),
                "name": name,
                "hostname": _pick(entry, "hostname", "host"),
                "addresses": list(_pick(entry, "addresses") or []),
                "network_name": _pick(entry, "networkName", "network_name"),
                "thread_version": _pick(entry, "threadVersion", "thread_version"),
                "ext_pan_id": ext_hex(_pick(entry, "extendedPanId", "ext_pan_id", "xp")),
                "partition_id": _pick(entry, "partitionId", "partition_id"),
                "vendor": _pick(entry, "vendorName", "vendor"),
                "model": _pick(entry, "modelName", "model"),
                "source_id": SOURCE_ID,
                "observed_at": observed_at,
            }
        )
        routers.append(
            {
                "id": f"br-{ext.replace(':', '')}",
                "router_id": None,
                "rloc16": None,
                "ext_address": ext,
                "role": "router",
                "name": name,
                "is_border_router": True,
                "vendor": _pick(entry, "vendorName", "vendor"),
                "model": _pick(entry, "modelName", "model"),
                "source_id": SOURCE_ID,
                "observed_at": observed_at,
                "status": "ok",
            }
        )
    return routers, border_routers


def normalize_topology_result(result: Any, observed_at: str) -> tuple[list[dict], list[dict], list[dict]]:
    """matterjs-server v1.5.5 NetworkTopology, schema 13/14."""
    from datetime import datetime, timezone
    if not isinstance(result, dict) or not isinstance(result.get("connections"), list) or not isinstance(result.get("nodes"), list):
        raise TransportFailure("unsupported", "topology_graph_contract_unavailable")
    stamp = result.get("collected_at")
    try:
        collected = datetime.fromtimestamp(stamp / 1000, timezone.utc).isoformat() if isinstance(stamp, (int, float)) else None
    except (ValueError, OverflowError, OSError):
        raise TransportFailure("malformed", "invalid_topology_timestamp")
    routers, children, links = [], [], []
    admitted = {}
    for entry in result.get("nodes", []):
        if not isinstance(entry, dict) or entry.get("network_type") != "thread":
            continue
        if entry.get("kind") not in ("matter", "border_router", "thread_unknown"):
            continue
        graph_id = entry.get("id")
        if not isinstance(graph_id, str):
            continue
        ext = norm_ext(entry.get("ext_address"))
        pan = ext_hex(entry.get("ext_pan_id"))
        scope = f"net-{pan}" if pan else None
        role = entry.get("role") or "unknown"
        available = entry.get("available")
        row = {
            "id": f"graph-{graph_id}", "graph_id": graph_id,
            "ext_address": ext, "network_id": scope, "network_type": "thread",
            "role": role, "rloc16": entry.get("rloc16"),
            "is_border_router": entry.get("kind") == "border_router",
            "is_online": available, "status": "offline" if available is False else "unknown",
            "source_id": SOURCE_ID, "source_method": "get_network_topology",
            "observed_at": collected, "received_at": observed_at,
            "timestamp_kind": "graph_assembled", "metric_observed_at": None,
        }
        admitted[graph_id] = row
        (children if role in ("end_device", "sleepy_end_device") else routers).append(row)
    for edge in result["connections"]:
        if not isinstance(edge, dict) or edge.get("network") != "thread":
            continue
        a, b = admitted.get(edge.get("source")), admitted.get(edge.get("target"))
        if not a or not b:
            continue
        if a["network_id"] and b["network_id"] and a["network_id"] != b["network_id"]:
            continue
        for origin, target, direction in ((a, b, "source_to_target"), (b, a, "target_to_source")):
            metric = edge.get(direction)
            metric = metric if isinstance(metric, dict) else {}
            links.append({
                "from_id": origin["id"], "to_id": target["id"],
                "from_ext": origin["ext_address"], "to_ext": target["ext_address"],
                "network_id": origin["network_id"] if origin["network_id"] == target["network_id"] else None,
                "network": "thread", "direction": direction,
                "strength": metric.get("strength", "unknown"),
                "lqi": metric.get("lqi"), "rssi_last": metric.get("rssi"),
                "link_margin": None, "path_cost": edge.get("path_cost"),
                "via_route_table": edge.get("via_route_table", False),
                "source_id": SOURCE_ID, "observed_at": collected, "received_at": observed_at,
            })
    return routers, children, links


def fetch_matter_fragment(client: MatterServerClient, *, source_id: str = SOURCE_ID) -> dict[str, Any]:
    """Poll the Matter Server and return {fragment, matter} (never raises)."""
    observed_at = utc_now()
    problems: list[str] = []
    try:
        nodes_result = client.command("get_nodes")
    except TransportFailure as failure:
        fragment = failure_fragment(
            source_id, "matter_server", failure,
            source_method="websocket:get_nodes", observer_id="matter-server",
        )
        empty_matter = {"source": fragment["source"], "nodes": []}
        return {"fragment": fragment, "matter": empty_matter}
    normalized = normalize_nodes_result(nodes_result, observed_at)
    routers = list(normalized["routers"])
    children = list(normalized["children"])
    links = list(normalized["links"])
    border_routers: list[dict[str, Any]] = []
    try:
        br_routers, br_entries = normalize_border_routers_result(
            client.command("get_thread_border_routers"), observed_at
        )
        known = {row.get("ext_address") for row in routers}
        routers.extend(row for row in br_routers if row.get("ext_address") not in known)
        border_routers.extend(br_entries)
    except TransportFailure as failure:
        problems.append(f"border_routers:{failure.detail}")
    try:
        graph_result = client.command("get_network_topology", {"refresh": False})
        topo_routers, topo_children, topo_links = normalize_topology_result(graph_result, observed_at)
        normalized["matter"] = normalize_nodes_result(nodes_result, observed_at, graph_result)["matter"]
        routers, children, links = topo_routers, topo_children, topo_links
    except TransportFailure as failure:
        problems.append(f"topology:{failure.detail}")
    # Diagnostics queries may start radio collection; polls consume cached graph evidence only.
    status = "partial" if problems else ("ok" if routers or children else "unknown")
    source = observation_source(
        source_id=source_id,
        provider="matter_server",
        status=status,
        observer_id="matter-server",
        source_method="websocket:get_nodes,get_thread_border_routers,get_network_topology",
        detail="; ".join(problems) if problems else None,
        capabilities={"nodes": True, "border_routers": not any(p.startswith("border_routers") for p in problems)},
        observed_at=observed_at,
        received_at=observed_at,
    )
    fragment = {
        "source": source,
        "network": normalized["network"],
        "routers": routers,
        "children": children,
        "routes": [],
        "links": links,
        "border_routers": border_routers,
    }
    normalized["matter"]["source"] = source
    return {"fragment": fragment, "matter": normalized["matter"]}
