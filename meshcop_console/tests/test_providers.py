"""Provider, correlation, and admin tests with fixture transports.

No live router, Thread network, Matter Server, or production Home
Assistant is touched: every transport is an in-memory fake returning
documented response shapes with synthetic data.
"""
from __future__ import annotations

import json
import struct
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_ROOT))

from workbench.admin import AdminError, AdminService  # noqa: E402
from workbench.correlate import merge_fragments  # noqa: E402
from workbench.dataset import decode_dataset_tlvs  # noqa: E402
from workbench.models import observation_source  # noqa: E402
from workbench.providers.gl_live import GlRpcClient, fetch_gl_fragment  # noqa: E402
from workbench.providers.matter_live import (  # noqa: E402
    MatterServerClient,
    normalize_border_routers_result,
    normalize_nodes_result,
)
from workbench.providers.mdns import (  # noqa: E402
    build_registry,
    decode_state_bitmap,
    encode_name,
    fetch_mdns_fragment,
    parse_packet,
)
from workbench.providers.otbr import OtbrClient, fetch_otbr_fragment  # noqa: E402
from workbench.providers.transport import TransportFailure  # noqa: E402


# ---------------------------------------------------------------------------
# mDNS
# ---------------------------------------------------------------------------

def _rr(name: str, rtype: int, rdata: bytes) -> bytes:
    return encode_name(name) + struct.pack(">HHIH", rtype, 1, 120, len(rdata)) + rdata


def _txt(pairs: list[bytes]) -> bytes:
    return b"".join(bytes([len(item)]) + item for item in pairs)


def _mdns_packet() -> bytes:
    instance = "Synthetic Speaker._meshcop._udp.local"
    records = [
        _rr("_meshcop._udp.local", 12, encode_name(instance)),
        _rr(instance, 33, struct.pack(">HHH", 0, 0, 49154) + encode_name("speaker.local")),
        _rr(
            instance,
            16,
            _txt(
                [
                    b"nn=Synthetic Net",
                    b"tv=1.4.0",
                    b"xa=02aa000000000001",
                    b"xp=1122334455667788",
                    b"pt=90abcdef",
                    b"at=0000000100000000",
                    b"sb=00000cb1",
                    b"vn=Synthetic Vendor",
                    b"mn=Speaker",
                    b"id=aabbccdd",
                ]
            ),
        ),
        _rr("speaker.local", 1, bytes([192, 0, 2, 44])),
    ]
    header = struct.pack(">HHHHHH", 0, 0x8400, 0, len(records), 0, 0)
    return header + b"".join(records)


class MdnsTest(unittest.TestCase):
    def test_registry_keyed_by_xa_with_decoded_state(self) -> None:
        registry = build_registry(parse_packet(_mdns_packet()))
        self.assertEqual(["02aa000000000001"], list(registry))
        entry = registry["02aa000000000001"]
        self.assertEqual("Synthetic Speaker", entry["name"])
        self.assertEqual("Synthetic Net", entry["network_name"])
        self.assertEqual("1122334455667788", entry["ext_pan_id"])
        self.assertEqual(["192.0.2.44"], entry["addresses"])
        self.assertEqual(49154, entry["ports"]["meshcop"])
        self.assertEqual("router", entry["state_bitmap"]["thread_role"])
        self.assertTrue(entry["state_bitmap"]["bbr_active"])
        self.assertFalse(entry["state_bitmap"]["bbr_primary"])
        self.assertTrue(entry["state_bitmap"]["epskc_supported"])

    def test_fragment_shape(self) -> None:
        fragment = fetch_mdns_fragment(records=parse_packet(_mdns_packet()))
        self.assertEqual("ok", fragment["source"]["status"])
        self.assertEqual("Synthetic Speaker", fragment["routers"][0]["name"])
        self.assertEqual("Synthetic Net", fragment["network"]["name"])

    def test_state_bitmap_empty(self) -> None:
        self.assertEqual({}, decode_state_bitmap(None))
        self.assertEqual({}, decode_state_bitmap("zzzz"))


# ---------------------------------------------------------------------------
# GL-S200 RPC
# ---------------------------------------------------------------------------

GL_STATUS = {
    "OpenThreadVersionAPI": "OPENTHREAD/2024",
    "OTBRVersion": "synthetic-otbr",
    "ThreadVersion": "1.4.0",
    "Network": {
        "Channel": 15,
        "ExtPanId": "1122334455667788",
        "NetworkKey": "00112233445566778899aabbccddeeff",
        "NetworkName": "Synthetic Net",
        "PanId": "0x1234",
        "PSKc": "ffeeddccbbaa99887766554433221100",
        "Passphrase": "synthetic-commissioner-credential",
        "OnMeshPrefix": ["fd00:db8:1::/64"],
        "LeaderData": {"PartitionId": 1234, "LeaderRouterId": 7},
    },
    "RCP": {"State": 3, "ExtAddress": "02:aa:00:00:00:00:00:09", "Rloc16": 0x2400},
}

GL_NETWORK_DATA = [
    {
        "ExtAddress": "02:aa:00:00:00:00:00:09",
        "Name": "Synthetic Border Router",
        "Rloc16": 0x2400,
        "Version": "v1.4.0",
        "IsBorderRouter": True,
        "IsLeader": False,
        "NeighborRouterTable": [
            {
                "ExtAddress": "02:aa:00:00:00:00:00:01",
                "Rloc16": 0x0400,
                "AvgRssi": -40,
                "LastRssi": -42,
                "LinkMargin": 60,
                "FrameErrorRate": 0.0,
                "MessageErrorRate": 0.0,
            }
        ],
        "ChildTable": [
            {
                "ExtAddress": "aa:00:00:00:00:00:00:77",
                "Rloc16": 0x2405,
                "Age": 12,
                "AvgRssi": -60,
                "LastRssi": -61,
                "LinkMargin": 30,
            }
        ],
    }
]

GL_DEVICE_LIST = {
    "DeviceList": [
        {
            "ExtAddress": "02:aa:00:00:00:00:00:09",
            "Name": "Synthetic Border Router",
            "VendorName": "Synthetic Vendor",
            "ProductName": "S200-like",
            "IsOnline": True,
            "IsBorderRouter": True,
        },
        {
            "ExtAddress": "aa:00:00:00:00:00:00:99",
            "Name": "Forgotten Sensor",
            "IsOnline": False,
            "LastUpdate": 1000,
        },
    ]
}


def _gl_post_factory(denied: bool = False):
    def post(method: str, url: str, **kwargs):
        if denied:
            return {"error": {"code": -32000, "message": "Access denied"}}
        payload = kwargs["body"]
        rpc_method = payload["params"][2]
        results = {
            "get_status": GL_STATUS,
            "get_network_data": GL_NETWORK_DATA,
            "get_neighbor_list": {"NeighborNumber": 0, "NeighborList": []},
            "get_device_list": GL_DEVICE_LIST,
            "get_leader_data": {"LeaderData": {"PartitionId": 1234, "LeaderRouterId": 7}},
            "get_bbr_status": {"Enable": True, "State": "Primary"},
        }
        return {"jsonrpc": "2.0", "id": "0", "result": results[rpc_method]}

    return post


class GlLiveTest(unittest.TestCase):
    def test_fragment_normalizes_and_keeps_credentials_out(self) -> None:
        client = GlRpcClient("http://192.0.2.1", post=_gl_post_factory())
        fragment = fetch_gl_fragment(client)
        self.assertEqual("ok", fragment["source"]["status"])
        self.assertEqual("Synthetic Net", fragment["network"]["name"])
        self.assertEqual(1, len(fragment["routers"]))
        self.assertEqual(1, len(fragment["children"]))
        self.assertTrue(fragment["links"])
        text = json.dumps(fragment)
        self.assertNotIn("00112233445566778899aabbccddeeff", text)
        self.assertNotIn("ffeeddccbbaa99887766554433221100", text)
        self.assertNotIn("synthetic-commissioner-credential", text)

    def test_access_denied_degrades(self) -> None:
        client = GlRpcClient("http://192.0.2.1", post=_gl_post_factory(denied=True))
        fragment = fetch_gl_fragment(client)
        self.assertEqual("access_denied", fragment["source"]["status"])
        self.assertEqual([], fragment["routers"])

    def test_dataset_view_includes_credentials_for_admin_only(self) -> None:
        client = GlRpcClient("http://192.0.2.1", post=_gl_post_factory())
        dataset = client.fetch_dataset()
        self.assertEqual("00112233445566778899aabbccddeeff", dataset["network_key"])
        self.assertEqual("synthetic-commissioner-credential", dataset["commissioner_credential"])


# ---------------------------------------------------------------------------
# OTBR REST + dataset TLVs
# ---------------------------------------------------------------------------

def _tlv(tlv_type: int, value: bytes) -> bytes:
    return bytes([tlv_type, len(value)]) + value


def _dataset_hex() -> str:
    body = b"".join(
        [
            _tlv(0, bytes([0]) + (15).to_bytes(2, "big")),
            _tlv(1, bytes.fromhex("1234")),
            _tlv(2, bytes.fromhex("1122334455667788")),
            _tlv(4, bytes.fromhex("00112233445566778899aabbccddeeff")),
            _tlv(5, b"Synthetic Net\x00"),
            _tlv(6, bytes.fromhex("ffeeddccbbaa99887766554433221100")),
            _tlv(8, bytes.fromhex("fd000db800010000") + bytes([64])),
        ]
    )
    return body.hex()


class OtbrTest(unittest.TestCase):
    def test_dataset_tlv_decode(self) -> None:
        decoded = decode_dataset_tlvs(_dataset_hex())
        self.assertEqual("Synthetic Net", decoded["network_name"])
        self.assertEqual(15, decoded["channel"])
        self.assertEqual("1122334455667788", decoded["ext_pan_id"])
        self.assertIn("fd00:db8:1:0:0:0:0:0/64", decoded["mesh_local_prefix"])

    def test_normal_poll_never_reads_dataset_or_diagnostics(self) -> None:
        calls = []
        def get(method, url, **kwargs):
            calls.append(url)
            if url.endswith("/api/node"):
                return {"State": "router"}
            raise AssertionError(url)
        fragment = fetch_otbr_fragment(OtbrClient("http://192.0.2.2", get=get))
        self.assertEqual("partial", fragment["source"]["status"])
        self.assertEqual(["http://192.0.2.2/api/node"], calls)

    def test_explicit_dataset_contract_path(self) -> None:
        def get(method, url, **kwargs):
            self.assertEqual("http://192.0.2.2/node/dataset/active", url)
            return _dataset_hex()
        self.assertIsNotNone(OtbrClient("http://192.0.2.2", get=get).fetch_dataset())


# ---------------------------------------------------------------------------
# Matter Server WebSocket
# ---------------------------------------------------------------------------

class _FakeSocket:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)
        self.sent = b""

    def settimeout(self, _value: float) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def recv(self, _count: int) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""

    def close(self) -> None:
        pass


def _ws_frame(payload: bytes) -> bytes:
    return bytes([0x81, len(payload)]) + payload


class MatterLiveTest(unittest.TestCase):
    def _client(self, result) -> MatterServerClient:
        response = json.dumps({"message_id": "mcc-1", "result": result}).encode()
        banner = json.dumps({"message_id": "server", "result": None}).encode()
        chunks = [
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n",
            _ws_frame(banner),
            _ws_frame(response),
        ]
        return MatterServerClient(
            "ws://192.0.2.3:5580/ws", sock_factory=lambda addr, timeout=None: _FakeSocket(chunks)
        )

    def test_command_round_trip_skips_banner(self) -> None:
        client = self._client([{"node_id": 5}])
        self.assertEqual([{"node_id": 5}], client.command("get_nodes"))

    def test_nodes_normalization_builds_topology(self) -> None:
        nodes = [
            {
                "node_id": 5,
                "available": True,
                "attributes": {
                    "0/40/1": "Synthetic Vendor",
                    "0/40/3": "Synthetic Plug",
                    "0/53/0": 15,
                    "0/53/1": 5,
                    "0/53/2": "Synthetic Net",
                    "0/53/4": 0x1122334455667788,
                    "0/51/0": [{"4": "AqoAAAAAAAE=", "7": 4}],
                    "0/53/64": 0x0400,
                    "0/53/7": [
                        {
                            "extAddress": 0x02AA000000000009,
                            "rloc16": 0x2400,
                            "averageRssi": -44,
                            "lastRssi": -45,
                            "lqi": 3,
                        }
                    ],
                    "0/53/8": [
                        {
                            "extAddress": 0x02AA000000000009,
                            "routerId": 9,
                            "pathCost": 1,
                            "lqiIn": 3,
                            "lqiOut": 2,
                        }
                    ],
                },
            }
        ]
        outcome = normalize_nodes_result(nodes, "2026-12-11T00:00:00Z")
        self.assertEqual(1, len(outcome["routers"]))
        self.assertEqual("02:aa:00:00:00:00:00:01", outcome["routers"][0]["ext_address"])
        self.assertEqual(1, len(outcome["links"]))
        self.assertEqual(1, outcome["links"][0]["path_cost"])
        matter_node = outcome["matter"]["nodes"][0]
        self.assertEqual("02:aa:00:00:00:00:00:01", matter_node["thread_ext_address"])
        self.assertEqual("net-1122334455667788", matter_node["thread_network_id"])

    def test_border_router_result_aliases(self) -> None:
        routers, entries = normalize_border_routers_result(
            [
                {
                    "extAddress": "02aa000000000009",
                    "instanceName": "Synthetic Border Router",
                    "networkName": "Synthetic Net",
                    "vendorName": "Synthetic Vendor",
                    "addresses": ["192.0.2.9"],
                }
            ],
            "2026-12-11T00:00:00Z",
        )
        self.assertEqual(1, len(routers))
        self.assertEqual("Synthetic Border Router", entries[0]["name"])


# ---------------------------------------------------------------------------
# Correlation
# ---------------------------------------------------------------------------

def _fragment(source_id: str, provider: str, routers=None, children=None, observed="2026-12-11T20:00:00Z", **extra):
    fragment = {
        "source": observation_source(
            source_id=source_id,
            provider=provider,
            status="ok",
            observer_id=source_id,
            source_method="test",
            observed_at=observed,
            received_at=observed,
        ),
        "network": {"id": "net-synthetic"},
        "routers": routers or [],
        "children": children or [],
        "routes": [],
        "links": [],
        "border_routers": [],
    }
    fragment.update(extra)
    return fragment


class CorrelateTest(unittest.TestCase):
    def test_mdns_name_wins_and_sources_merge(self) -> None:
        ext = "02:aa:00:00:00:00:00:01"
        mdns = _fragment(
            "mdns",
            "mdns",
            routers=[{"id": "br-02aa000000000001", "ext_address": ext, "role": "router",
                      "name": "Friendly Speaker", "is_border_router": True,
                      "source_id": "mdns", "observed_at": "2026-12-11T20:00:00Z", "status": "ok"}],
        )
        gl = _fragment(
            "gl-s200",
            "gl_s200",
            routers=[{"id": "router-1", "router_id": 1, "ext_address": ext, "role": "router",
                      "name": "BorderRouter", "source_id": "gl-s200",
                      "observed_at": "2026-12-11T20:00:00Z", "status": "ok"}],
        )
        merged = merge_fragments([mdns, gl], stale_after_seconds=900,
                                 now=datetime(2026, 12, 11, 20, 1, tzinfo=timezone.utc))
        self.assertEqual(1, len(merged["routers"]))
        row = merged["routers"][0]
        self.assertEqual("Friendly Speaker", row["name"])
        self.assertEqual({"mdns", "gl-s200"}, set(row["sources"]))
        self.assertEqual("router-1", row["id"])
        self.assertTrue(row["is_border_router"])

    def test_gl_absent_still_merges(self) -> None:
        ext = "02:aa:00:00:00:00:00:02"
        mdns = _fragment(
            "mdns", "mdns",
            routers=[{"id": "br-x", "ext_address": ext, "role": "leader", "name": "Only MDNS",
                      "source_id": "mdns", "observed_at": "2026-12-11T20:00:00Z", "status": "ok"}],
        )
        merged = merge_fragments([mdns], stale_after_seconds=900,
                                 now=datetime(2026, 12, 11, 20, 1, tzinfo=timezone.utc))
        self.assertEqual(1, len(merged["routers"]))
        self.assertEqual("leader", merged["routers"][0]["role"])

    def test_offline_and_vanished_devices_go_stale_not_dropped(self) -> None:
        ext = "02:aa:00:00:00:00:00:03"
        gl = _fragment(
            "gl-s200", "gl_s200",
            routers=[{"id": "router-3", "router_id": 3, "ext_address": ext, "role": "router",
                      "is_online": False, "source_id": "gl-s200",
                      "observed_at": "2026-12-11T20:00:00Z", "status": "ok"}],
        )
        now = datetime(2026, 12, 11, 20, 1, tzinfo=timezone.utc)
        merged = merge_fragments([gl], stale_after_seconds=900, now=now)
        self.assertEqual([], merged["routers"])
        self.assertEqual(1, len(merged["stale_devices"]))
        carried = merge_fragments(
            [_fragment("mdns", "mdns")],
            stale_after_seconds=900,
            now=now + timedelta(minutes=5),
            previous_devices=merged["stale_devices"],
        )
        self.assertEqual(1, len(carried["stale_devices"]))


# ---------------------------------------------------------------------------
# Admin service
# ---------------------------------------------------------------------------

class _FakeGlClient(GlRpcClient):
    def __init__(self) -> None:
        super().__init__("http://192.0.2.1", post=lambda *a, **k: {})
        self.joiners: list[dict] = []

    def list_joiners(self):
        return [dict(row) for row in self.joiners]

    def add_joiner(self, eui64, pskd, timeout):
        self.joiners.append({"eui64": eui64, "pskd": pskd, "status": 0})

    def remove_joiner(self, eui64):
        self.joiners = [row for row in self.joiners if row["eui64"] != eui64]

    def fetch_dataset(self):
        return {"network_name": "Synthetic Net", "network_key": "aa" * 16, "pskc": "bb" * 16}


class AdminTest(unittest.TestCase):
    def test_disabled_admin_refuses(self) -> None:
        service = AdminService(enabled=False, gl_client=_FakeGlClient())
        with self.assertRaises(AdminError):
            service.dataset_view()

    def test_joiner_add_remove_verify_by_reread(self) -> None:
        service = AdminService(enabled=True, gl_client=_FakeGlClient())
        added = service.add_joiner("gl-s200", "02:aa:00:00:00:00:00:55", "SYNTHETIC-PSKd", 600)
        self.assertTrue(added["verified"])
        listed = service.list_joiners("gl-s200")
        self.assertEqual("••••", listed["joiners"][0]["pskd"])
        removed = service.remove_joiner("gl-s200", "02:aa:00:00:00:00:00:55")
        self.assertTrue(removed["verified"])

    def test_dataset_view_shape(self) -> None:
        service = AdminService(enabled=True, gl_client=_FakeGlClient())
        view = service.dataset_view()
        self.assertEqual("ok", view["sources"][0]["status"])
        self.assertEqual("Synthetic Net", view["sources"][0]["dataset"]["network_name"])
        self.assertFalse(service.status()["dataset_editing"])


class LiveServerSmokeTest(unittest.TestCase):
    """Live mode with nothing configured must still serve a valid snapshot."""

    def test_live_mode_no_providers(self) -> None:
        import os
        import socket
        import subprocess
        import tempfile
        import time
        from urllib.request import Request, urlopen

        temp = tempfile.TemporaryDirectory()
        data = Path(temp.name)
        (data / "options.json").write_text(
            '{"provider_mode":"live","retention":4,"mdns_enabled":false,"admin_tools":true}'
        )
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        env = os.environ | {
            "PYTHONPATH": str(APP_ROOT),
            "MCC_DATA_ROOT": str(data),
            "MCC_OPTIONS_PATH": str(data / "options.json"),
            "MCC_DEV_ALLOW_LOCAL": "1",
        }
        script = (
            "from server import WorkbenchServer,WorkbenchState; "
            f"WorkbenchServer(('127.0.0.1',{port}),WorkbenchState()).serve_forever()"
        )
        process = subprocess.Popen([sys.executable, "-c", script], cwd=APP_ROOT, env=env)
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.time() + 10
            health = None
            while time.time() < deadline:
                try:
                    with urlopen(f"{base}/health", timeout=3) as response:
                        health = json.loads(response.read())
                    break
                except OSError:
                    time.sleep(0.1)
            self.assertIsNotNone(health)
            self.assertEqual("live", health["provider_mode"])
            self.assertEqual("0.4.0", health["version"])
            with urlopen(f"{base}/api/snapshot", timeout=3) as response:
                snapshot = json.loads(response.read())
            self.assertFalse(snapshot["fixture_mode"])
            self.assertEqual([], snapshot["thread"]["routers"])
            with urlopen(f"{base}/api/admin/status", timeout=3) as response:
                status = json.loads(response.read())
            self.assertTrue(status["enabled"])
            self.assertFalse(status["dataset_editing"])
            with urlopen(f"{base}/api/admin/dataset", timeout=3) as response:
                dataset = json.loads(response.read())
            self.assertEqual([], dataset["sources"])
            request = Request(f"{base}/api/admin/joiners", method="POST", data=b"{}")
            try:
                urlopen(request, timeout=3)
                self.fail("joiner POST without confirmation must be rejected")
            except Exception as error:  # HTTPError 400
                self.assertEqual(400, getattr(error, "code", None))
        finally:
            process.terminate()
            process.wait(timeout=5)
            temp.cleanup()


if __name__ == "__main__":
    unittest.main()
