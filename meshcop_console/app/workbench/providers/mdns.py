"""Passive MeshCoP / TREL mDNS discovery: the border-router identity plane.

Browses ``_meshcop._udp.local`` and ``_trel._udp.local`` with a minimal
stdlib DNS-SD implementation (the App image ships no zeroconf). The registry
is keyed by extended address (TXT ``xa``) because that is the one identifier
every other source also reports. No credentials are involved and nothing is
sent to a border router beyond the standard multicast browse query.
"""
from __future__ import annotations

import socket
import struct
import time
from typing import Any, Callable

from ..models import ext_hex, norm_ext, observation_source, utc_now
from .transport import TransportFailure

MDNS_GROUP = "224.0.0.251"
MDNS_PORT = 5353
MESHCOP_SERVICE = "_meshcop._udp.local"
TREL_SERVICE = "_trel._udp.local"

TYPE_A = 1
TYPE_PTR = 12
TYPE_TXT = 16
TYPE_AAAA = 28
TYPE_SRV = 33


# ---------------------------------------------------------------------------
# DNS wire codec
# ---------------------------------------------------------------------------

def encode_name(name: str) -> bytes:
    out = bytearray()
    for label in name.rstrip(".").split("."):
        encoded = label.encode("utf-8", "replace")
        out.append(len(encoded))
        out.extend(encoded)
    out.append(0)
    return bytes(out)


def build_query(services: list[str], query_id: int = 0x4D43) -> bytes:
    questions = b""
    for service in services:
        questions += encode_name(service) + struct.pack(">HH", TYPE_PTR, 0x8001)
    header = struct.pack(">HHHHHH", query_id, 0x0000, len(services), 0, 0, 0)
    return header + questions


def decode_name(packet: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    jumped = False
    next_offset = offset
    guard = 0
    while offset < len(packet):
        guard += 1
        if guard > 128:
            raise ValueError("name compression loop")
        length = packet[offset]
        if length == 0:
            if not jumped:
                next_offset = offset + 1
            break
        if length & 0xC0 == 0xC0:
            if offset + 1 >= len(packet):
                raise ValueError("truncated compression pointer")
            pointer = ((length & 0x3F) << 8) | packet[offset + 1]
            if not jumped:
                next_offset = offset + 2
            offset = pointer
            jumped = True
            continue
        start = offset + 1
        labels.append(packet[start : start + length].decode("utf-8", "replace"))
        offset = start + length
    return ".".join(labels), next_offset


def parse_packet(packet: bytes) -> list[dict[str, Any]]:
    """Parse the answer/authority/additional records of one DNS packet."""
    if len(packet) < 12:
        return []
    _id, _flags, qd, an, ns, ar = struct.unpack(">HHHHHH", packet[:12])
    offset = 12
    for _ in range(qd):
        _name, offset = decode_name(packet, offset)
        offset += 4
    records: list[dict[str, Any]] = []
    for _ in range(an + ns + ar):
        if offset >= len(packet):
            break
        name, offset = decode_name(packet, offset)
        if offset + 10 > len(packet):
            break
        rtype, _rclass, _ttl, rdlength = struct.unpack(">HHIH", packet[offset : offset + 10])
        offset += 10
        rdata_start = offset
        rdata = packet[offset : offset + rdlength]
        offset += rdlength
        record: dict[str, Any] = {"name": name, "type": rtype}
        try:
            if rtype == TYPE_PTR:
                record["target"], _ = decode_name(packet, rdata_start)
            elif rtype == TYPE_SRV and len(rdata) >= 6:
                record["priority"], record["weight"], record["port"] = struct.unpack(
                    ">HHH", rdata[:6]
                )
                record["target"], _ = decode_name(packet, rdata_start + 6)
            elif rtype == TYPE_TXT:
                record["txt"] = _parse_txt(rdata)
            elif rtype == TYPE_A and len(rdata) == 4:
                record["address"] = socket.inet_ntoa(rdata)
            elif rtype == TYPE_AAAA and len(rdata) == 16:
                record["address"] = socket.inet_ntop(socket.AF_INET6, rdata)
        except (ValueError, IndexError, struct.error):
            continue
        records.append(record)
    return records


def _parse_txt(rdata: bytes) -> dict[str, str]:
    entries: dict[str, str] = {}
    offset = 0
    while offset < len(rdata):
        length = rdata[offset]
        offset += 1
        chunk = rdata[offset : offset + length]
        offset += length
        if not chunk:
            continue
        if b"=" in chunk:
            key, _, value = chunk.partition(b"=")
            entries[key.decode("ascii", "replace").strip().lower()] = value.decode(
                "utf-8", "replace"
            )
        else:
            entries[chunk.decode("ascii", "replace").strip().lower()] = ""
    return entries


# ---------------------------------------------------------------------------
# Browse (socket transport is injectable for tests)
# ---------------------------------------------------------------------------

def _default_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, 15, 1)  # SO_REUSEPORT where present
    except (AttributeError, OSError):
        pass
    sock.bind(("", MDNS_PORT))
    membership = socket.inet_aton(MDNS_GROUP) + socket.inet_aton("0.0.0.0")
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
    return sock


def browse_mdns(
    duration: float = 3.0,
    *,
    sock_factory: Callable[[], Any] | None = None,
) -> list[dict[str, Any]]:
    """Collect DNS records for both Thread services for ``duration`` seconds."""
    factory = sock_factory or _default_socket
    try:
        sock = factory()
    except OSError as error:
        raise TransportFailure("offline", f"mdns_socket:{type(error).__name__}") from error
    records: list[dict[str, Any]] = []
    try:
        sock.sendto(build_query([MESHCOP_SERVICE, TREL_SERVICE]), (MDNS_GROUP, MDNS_PORT))
        deadline = time.monotonic() + max(0.2, duration)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(remaining)
            try:
                packet, _addr = sock.recvfrom(65536)
            except (socket.timeout, TimeoutError):
                break
            except OSError:
                break
            records.extend(parse_packet(packet))
    finally:
        try:
            sock.close()
        except Exception:  # noqa: BLE001 - cleanup only
            pass
    return records


# ---------------------------------------------------------------------------
# Registry assembly
# ---------------------------------------------------------------------------

def _txt_hex(value: str | None) -> str | None:
    """MeshCoP TXT values arrive as hex text; tolerate raw bytes-as-text too."""
    if value is None:
        return None
    text = value.strip().lower()
    if not text:
        return None
    if all(char in "0123456789abcdef" for char in text) and len(text) % 2 == 0:
        return text
    return text.encode("utf-8", "replace").hex()


def decode_state_bitmap(raw_hex: str | None) -> dict[str, Any]:
    """Decode the MeshCoP ``sb`` state bitmap (OpenThread border_agent.h)."""
    if not raw_hex:
        return {}
    try:
        value = int(raw_hex, 16)
    except ValueError:
        return {}
    connection_modes = {0: "disabled", 1: "pskc", 2: "pskd", 3: "vendor"}
    roles = {0: "disabled", 1: "child", 2: "router", 3: "leader"}
    return {
        "raw": raw_hex,
        "connection_mode": connection_modes.get(value & 0x7, "unknown"),
        "thread_interface_up": ((value >> 3) & 0x3) == 2,
        "bbr_active": bool(value & (1 << 7)),
        "bbr_primary": bool(value & (1 << 8)),
        "thread_role": roles.get((value >> 9) & 0x3, "unknown"),
        "epskc_supported": bool(value & (1 << 11)),
    }


def build_registry(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Merge raw DNS records into border-router entries keyed by xa hex."""
    instances: dict[str, dict[str, Any]] = {}
    hosts: dict[str, set[str]] = {}
    for record in records:
        name = str(record.get("name", ""))
        if record.get("type") == TYPE_PTR and record.get("target"):
            service = MESHCOP_SERVICE if name.startswith("_meshcop") else TREL_SERVICE
            entry = instances.setdefault(
                str(record["target"]), {"services": set(), "txt": {}, "hostname": None, "ports": {}}
            )
            entry["services"].add("meshcop" if service == MESHCOP_SERVICE else "trel")
        elif record.get("type") in (TYPE_A, TYPE_AAAA) and record.get("address"):
            hosts.setdefault(name, set()).add(str(record["address"]))
    for record in records:
        name = str(record.get("name", ""))
        entry = instances.get(name)
        if record.get("type") == TYPE_SRV and entry is not None:
            entry["hostname"] = record.get("target")
            # The SRV owner name is the service instance, which embeds the
            # service type: "Name._meshcop._udp.local" / "Name._trel._udp.local".
            if "_meshcop" in name:
                entry["ports"]["meshcop"] = record.get("port")
            elif "_trel" in name:
                entry["ports"]["trel"] = record.get("port")
        elif record.get("type") == TYPE_TXT and entry is not None:
            entry["txt"].update(record.get("txt") or {})
    registry: dict[str, dict[str, Any]] = {}
    for instance, entry in instances.items():
        txt = entry["txt"]
        xa = _txt_hex(txt.get("xa"))
        if not xa:
            continue
        friendly = instance.split("._")[0]
        hostname = entry.get("hostname")
        addresses = sorted(hosts.get(hostname, set())) if hostname else []
        state = decode_state_bitmap(_txt_hex(txt.get("sb")))
        registry[xa] = {
            "ext_address": norm_ext(xa),
            "ext_hex": xa,
            "name": friendly,
            "hostname": hostname,
            "addresses": addresses,
            "ports": dict(entry["ports"]),
            "services": sorted(entry["services"]),
            "network_name": txt.get("nn"),
            "thread_version": txt.get("tv"),
            "ext_pan_id": _txt_hex(txt.get("xp")),
            "partition_id": _txt_hex(txt.get("pt")),
            "active_timestamp": _txt_hex(txt.get("at")),
            "state_bitmap": state,
            "vendor": txt.get("vn"),
            "model": txt.get("mn"),
            "domain_name": txt.get("dn"),
            "border_agent_id": txt.get("id"),
            "bbr_port": txt.get("bb"),
        }
    return registry


def normalize_mdns_registry(
    registry: dict[str, dict[str, Any]],
    *,
    source_id: str = "mdns",
    observed_at: str | None = None,
) -> dict[str, Any]:
    """Project the registry into a thread fragment for correlation."""
    observed = observed_at or utc_now()
    routers: list[dict[str, Any]] = []
    border_routers: list[dict[str, Any]] = []
    network: dict[str, Any] = {}
    for entry in registry.values():
        state = entry.get("state_bitmap") or {}
        role = state.get("thread_role") or "router"
        if role in ("disabled", "child"):
            role = "router"  # a border agent is at least router-capable
        row = {
            "id": f"br-{entry['ext_hex']}",
            "router_id": None,
            "rloc16": None,
            "ext_address": entry["ext_address"],
            "role": role,
            "name": entry["name"],
            "is_border_router": True,
            "vendor": entry.get("vendor"),
            "model": entry.get("model"),
            "hostname": entry.get("hostname"),
            "addresses": entry.get("addresses") or [],
            "source_id": source_id,
            "observed_at": observed,
            "status": "ok",
        }
        routers.append(row)
        border_routers.append({**entry, "source_id": source_id, "observed_at": observed})
        if not network and entry.get("ext_pan_id"):
            network = {
                "id": f"net-{entry['ext_pan_id']}",
                "name": entry.get("network_name") or "unknown",
                "ext_pan_id": entry["ext_pan_id"],
                "partition_id": entry.get("partition_id"),
                "active_timestamp": entry.get("active_timestamp"),
                "source_id": source_id,
            }
    status = "ok" if registry else "timeout"
    source = observation_source(
        source_id=source_id,
        provider="mdns",
        status=status,
        observer_id="mdns-browser",
        source_method="dns_sd_browse:_meshcop._udp+_trel._udp",
        detail=None if registry else "no_mdns_responses",
        capabilities={"border_router_discovery": True, "trel_discovery": True},
        observed_at=observed,
        received_at=observed,
    )
    return {
        "source": source,
        "network": network,
        "routers": routers,
        "children": [],
        "routes": [],
        "links": [],
        "border_routers": border_routers,
    }


def fetch_mdns_fragment(
    *,
    duration: float = 3.0,
    source_id: str = "mdns",
    sock_factory: Callable[[], Any] | None = None,
    records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Browse (or accept injected records) and return the registry fragment."""
    if records is None:
        try:
            records = browse_mdns(duration, sock_factory=sock_factory)
        except TransportFailure as failure:
            from .transport import failure_fragment

            return failure_fragment(
                source_id,
                "mdns",
                failure,
                source_method="dns_sd_browse:_meshcop._udp+_trel._udp",
                observer_id="mdns-browser",
            )
    return normalize_mdns_registry(build_registry(records), source_id=source_id)
