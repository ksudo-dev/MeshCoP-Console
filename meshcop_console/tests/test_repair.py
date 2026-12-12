"""Synthetic schema-14 regression cases. Never connects to a provider."""
import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from workbench.providers.matter_live import normalize_topology_result, normalize_nodes_result, fetch_matter_fragment
from workbench.providers.transport import TransportFailure
from workbench.builder import build_live_snapshot
from workbench.history import SnapshotHistory
from workbench.redaction import sanitized_export

STAMP = "2026-12-11T00:00:00+00:00"
GRAPH = {
    "collected_at": 1796947200000,
    "nodes": [
        {"id": "1", "kind": "matter", "network_type": "thread", "node_id": 1,
         "ext_address": "0200000000000001", "ext_pan_id": "1122334455667788",
         "available": True, "role": "router", "is_bridge": True},
        {"id": "2", "kind": "matter", "network_type": "thread", "node_id": 2,
         "ext_address": "0200000000000002", "ext_pan_id": "1122334455667788",
         "available": False, "role": "sleepy_end_device"},
    ],
    "connections": [{"source": "1", "target": "2", "network": "thread", "strength": "strong",
                     "source_to_target": {"strength": "strong", "lqi": 3, "rssi": -44},
                     "path_cost": 1}],
}
NODES = [{"node_id": 1, "available": True, "endpoint_parents": {"1": 0, "2": 0},
          "attributes": {"0/40/3": "Synthetic Bridge", "1/29/0": [], "2/29/0": []}},
         {"node_id": 2, "available": False, "attributes": {"0/40/3": "Synthetic Sleepy"}}]


class RepairTest(unittest.TestCase):
    def test_direction_scope_offline_and_endpoint_contract(self):
        routers, children, links = normalize_topology_result(GRAPH, STAMP)
        self.assertEqual(2, len(links))
        self.assertEqual(-44, links[0]["rssi_last"])
        self.assertIsNone(links[1]["rssi_last"])
        self.assertEqual("unknown", links[1]["strength"])
        self.assertEqual("net-1122334455667788", children[0]["network_id"])
        self.assertEqual("offline", children[0]["status"])
        nodes = normalize_nodes_result(NODES, STAMP, GRAPH)["matter"]["nodes"]
        self.assertEqual([0, 1, 2], [n["endpoint"] for n in nodes if n["node_id"] == "1"])
        self.assertFalse(nodes[-1]["available"])

    def test_authoritative_connections_survive_merge(self):
        class Client:
            def command(self, command, args=None):
                if command == "get_nodes": return NODES
                if command == "get_thread_border_routers": return []
                if command == "get_network_topology":
                    self_args = args
                    if self_args != {"refresh": False}: raise AssertionError(args)
                    return GRAPH
                raise AssertionError("Unexpected radio collection: " + command)
        result = fetch_matter_fragment(Client())
        snapshot = build_live_snapshot([result["fragment"]], result["matter"], "synthetic", stale_after_seconds=315360000)
        self.assertEqual(2, len(snapshot["thread"]["links"]))
        self.assertEqual(1, len(snapshot["thread"]["stale_devices"]))
        self.assertEqual(-44, snapshot["thread"]["links"][0]["rssi_last"])
        self.assertIsNone(snapshot["thread"]["links"][1]["rssi_last"])

    def test_non_thread_rejected_in_graph_and_cached_export(self):
        graph = copy.deepcopy(GRAPH)
        graph["nodes"].append({"id": "excluded", "kind": "wifi_ap", "network_type": "wifi"})
        graph["connections"].append({"source": "1", "target": "excluded", "network": "wifi"})
        routers, children, links = normalize_topology_result(graph, STAMP)
        self.assertNotIn("excluded", json.dumps([routers, children, links]))
        snapshot = {"snapshot_id": "old", "thread": {}, "matter": {"nodes": [
            {"id": "excluded", "transport": "wifi", "ha_name": "NON_THREAD_SENTINEL"},
            {"id": "retained", "transport": "thread", "available": False}]},
            "correlations": [{"matter_id": "excluded"}]}
        raw = {"snapshots": [snapshot], "incidents": [{"subject_id": "excluded", "summary": "NON_THREAD_SENTINEL"}]}
        history = SnapshotHistory.restore(raw)
        self.assertNotIn("NON_THREAD_SENTINEL", json.dumps(history.serialize()))
        self.assertNotIn("NON_THREAD_SENTINEL", json.dumps(sanitized_export(snapshot, raw["incidents"])))
        self.assertIn("NON_THREAD_SENTINEL", json.dumps(raw))
        self.assertEqual("retained", history.snapshots[0]["matter"]["nodes"][0]["id"])

    def test_unknown_transport_is_not_admitted(self):
        self.assertEqual([], normalize_nodes_result([{"node_id": 1, "attributes": {}}], STAMP)["matter"]["nodes"])

    def test_empty_unsupported_failed_are_not_healthy(self):
        with self.assertRaises(TransportFailure):
            normalize_topology_result({"nodes": []}, STAMP)
        class Client:
            def command(self, command, args=None):
                raise TransportFailure("offline", "synthetic_timeout")
        self.assertEqual("offline", fetch_matter_fragment(Client())["fragment"]["source"]["status"])
        snapshot = build_live_snapshot([], {"nodes": []}, "empty")
        self.assertEqual("unsupported", snapshot["sources"][0]["status"])

    def test_conflicting_networks_never_get_an_edge(self):
        graph = copy.deepcopy(GRAPH)
        graph["nodes"][1]["ext_pan_id"] = "8877665544332211"
        self.assertEqual([], normalize_topology_result(graph, STAMP)[2])

    def test_invalid_graph_timestamp(self):
        graph = copy.deepcopy(GRAPH)
        graph["collected_at"] = float("inf")
        with self.assertRaises(TransportFailure):
            normalize_topology_result(graph, STAMP)

    def test_refresh_respects_retry_cooldown(self):
        import server
        import threading
        import time
        state = server.WorkbenchState.__new__(server.WorkbenchState)
        state.lock = threading.Lock()
        state.mode = "live"
        state._last_poll = time.monotonic()
        state._retry_delay = 120
        state.poll_interval = 60
        state.snapshot = {"snapshot_id": "cached"}
        state._poll_live = lambda: self.fail("Refresh bypassed cooldown")
        self.assertEqual("cached", state.refresh()["snapshot_id"])

    def test_distinct_network_scope_does_not_merge_addresses(self):
        from workbench.correlate import merge_fragments
        rows = [{"id": "one", "network_id": "net-one", "ext_address": "0200000000000001"},
                {"id": "two", "network_id": "net-two", "ext_address": "0200000000000001"}]
        result = merge_fragments([{"routers": rows, "source": {"id": "synthetic"}}])
        self.assertEqual(2, len(result["routers"]))

    def test_unscoped_observers_do_not_confirm_identity(self):
        from workbench.correlate import merge_fragments
        fragments = [{"source": {"id": source}, "routers": [
            {"id": source, "source_id": source, "ext_address": "0200000000000001"}]}
            for source in ("observer-a", "observer-b")]
        self.assertEqual(2, len(merge_fragments(fragments)["routers"]))

    def test_graph_and_border_discovery_survive_inventory_failure(self):
        class Client:
            def command(self, command, args=None):
                if command == "get_nodes":
                    raise TransportFailure("timeout", "do not retain this")
                if command == "get_network_topology":
                    return GRAPH
                if command == "get_thread_border_routers":
                    return [{"extAddressHex": "0200000000000009", "extendedPanIdHex": "1122334455667788",
                             "hostname": "PRIVATE_LABEL", "sources": ["meshcop"]}]
                raise AssertionError(command)
        outcome = fetch_matter_fragment(Client())
        snapshot = build_live_snapshot([outcome["fragment"]], outcome["matter"], "live-1")
        self.assertEqual(1, len(snapshot["sources"]))
        self.assertEqual("partial", snapshot["sources"][0]["status"])
        self.assertEqual(2, len(snapshot["thread"]["links"]))
        self.assertEqual(1, len(snapshot["thread"]["border_routers"]))
        self.assertNotIn("PRIVATE_LABEL", json.dumps(snapshot))
        self.assertNotIn("do not retain", json.dumps(snapshot))
        bundle = sanitized_export(snapshot, [])
        self.assertEqual(bundle["links"][0]["from_id"], bundle["links"][1]["to_id"])
        self.assertNotIn("graph-1", json.dumps(bundle))
        self.assertIsNone(bundle["links"][1]["path_cost"])

    def test_fallback_thread_interface_and_numeric_neighbor_tags(self):
        rows = [{"node_id": 1, "available": False, "attributes": {
            "0/51/0": [{"4": "AgAAAAAAAAE=", "7": 4}], "0/53/1": 5,
            "0/53/4": 0x1122334455667788, "0/53/63": 42,
            "0/53/7": [{"0": "AgAAAAAAAAI=", "5": 0, "7": -78}], "0/53/8": [{"0": "AgAAAAAAAAI=", "4": 2}]}}]
        snapshot = normalize_nodes_result(rows, STAMP)
        self.assertEqual("02:00:00:00:00:00:00:01", snapshot["matter"]["nodes"][0]["thread_ext_address"])
        self.assertEqual("offline", snapshot["matter"]["nodes"][0]["status"])
        link = snapshot["links"][0]
        self.assertEqual((0, -78, 2), (link["lqi"], link["rssi_last"], link["path_cost"]))
        self.assertEqual("02:00:00:00:00:00:00:02", link["from_ext"])
        self.assertEqual("02:00:00:00:00:00:00:01", link["to_ext"])

    def test_mixed_transport_never_admitted_from_diagnostic_cluster(self):
        row = {"node_id": 1, "attributes": {"0/53/4": 42, "0/53/1": 5}}
        self.assertEqual([], normalize_nodes_result([row], STAMP)["matter"]["nodes"])
        row["attributes"]["0/49/65532"] = 2
        graph = copy.deepcopy(GRAPH)
        graph["nodes"][0]["network_type"] = "wifi"
        denied = normalize_nodes_result([row], STAMP, graph)
        self.assertEqual([], denied["matter"]["nodes"])
        self.assertEqual([], denied["routers"])
        snapshot = {"thread": {"routers": [{"kind": "wifi_ap", "id": "DENIED"}, {"id": "DENIED"}],
                               "links": [{"from_id": "DENIED", "to_id": "DENIED"}], "aps": ["DENIED"]},
                    "matter": {"nodes": [], "aps": ["DENIED"]}, "wifi_aps": ["DENIED"],
                    "correlations": [{"thread_id": "DENIED"}]}
        restored = SnapshotHistory.restore({"snapshots": [snapshot]})
        self.assertNotIn("DENIED", json.dumps(restored._snapshots))
        self.assertNotIn("DENIED", json.dumps(restored.serialize()))

    def test_endpoints_share_one_owner_but_competing_claims_are_ambiguous(self):
        from workbench.providers.matter import correlate_thread_and_matter
        nodes = normalize_nodes_result(NODES, STAMP, GRAPH)["matter"]["nodes"][:3]
        routers = normalize_topology_result(GRAPH, STAMP)[0]
        matches = correlate_thread_and_matter(routers, nodes)
        self.assertEqual(["matched"] * 3, [r["status"] for r in matches])
        nodes.append({**nodes[0], "node_id": "44", "id": "matter-44-ep-0"})
        conflicts = correlate_thread_and_matter(routers, nodes)
        self.assertEqual(["ambiguous"] * 4, [r["status"] for r in conflicts if r["matter_id"]])

    def test_scope_missing_or_conflicting_never_becomes_a_join(self):
        from workbench.correlate import merge_fragments
        graph = copy.deepcopy(GRAPH)
        del graph["nodes"][1]["ext_pan_id"]
        routers, children, links = normalize_topology_result(graph, STAMP)
        merged = merge_fragments([{"network": {"id": "net-primary"}, "routers": routers,
                                   "children": children, "links": links, "source": {"id": "matter-server"}}])
        self.assertIsNone(next(r for r in merged["stale_devices"] if r["id"] == "graph-2")["network_id"])
        rows = copy.deepcopy(NODES)
        rows[0]["attributes"]["0/53/4"] = 0x8877665544332211
        self.assertIsNone(normalize_nodes_result(rows, STAMP, GRAPH)["matter"]["nodes"][0]["thread_ext_address"])

    def test_retry_is_independent_and_does_not_retain_exception_payloads(self):
        import server
        from unittest.mock import Mock, patch
        state = server.WorkbenchState.__new__(server.WorkbenchState)
        state._backoff, state.poll_interval = {}, 30
        broken = Mock(side_effect=ValueError("PRIVATE_DATA"))
        good = Mock(return_value={"source": {"id": "good", "status": "ok"}})
        with patch("server.time.monotonic", return_value=0) as clock:
            for instant in (0, 30, 60):
                clock.return_value = instant
                outcome = state._read_source("bad", "otbr", broken)
                state._read_source("good", "mdns", good)
                self.assertNotIn("PRIVATE_DATA", json.dumps(outcome))
        self.assertEqual(2, broken.call_count)
        self.assertEqual(3, good.call_count)
        self.assertEqual(120, outcome["source"]["retry_seconds"])

    def test_otbr_json_api_inventory_is_passive_and_preserves_zero(self):
        from workbench.providers.otbr import OtbrClient, fetch_otbr_fragment
        def get(method, url, **kwargs):
            self.assertEqual(("GET", "http://example.invalid/api/node"), (method, url))
            return {"data": {"attributes": {"routerId": 0, "extAddress": "0200000000000009",
                    "extPanId": "AABBCCDDEEFF0011", "leaderData": {"partitionId": 0, "leaderRouterId": 0}}}}
        fragment = fetch_otbr_fragment(OtbrClient("http://example.invalid", get=get))
        self.assertEqual("net-aabbccddeeff0011", fragment["network"]["id"])
        self.assertEqual(0, fragment["network"]["partition_id"])
        self.assertEqual(0, fragment["routers"][0]["router_id"])

    def test_restart_separates_demo_and_live_and_preserves_legacy_file(self):
        import server
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            options, legacy = folder / "options.json", folder / "meshcop-history.json"
            legacy.write_text(json.dumps({"snapshots": [
                {"fixture_mode": True, "snapshot_id": "fixture-1", "thread": {}, "matter": {}},
                {"fixture_mode": False, "snapshot_id": "live-9", "thread": {}, "matter": {}}
            ]}))
            before = legacy.read_bytes()
            with patch.object(server, "OPTIONS_PATH", options), patch.object(server, "DATA_ROOT", folder), patch.dict(server.os.environ, {}, clear=True):
                for mode in ("live", "fixture"):
                    options.write_text(json.dumps({"provider_mode": mode}))
                    state = server.WorkbenchState()
                    snapshots = state.history_bundle()["snapshots"]
                    self.assertEqual([mode == "fixture"], [s["fixture_mode"] for s in snapshots])
                    if mode == "live":
                        self.assertEqual("live-10", state.current()["snapshot_id"])
                        self.assertFalse(hasattr(state, "_poller"))
            self.assertEqual(before, legacy.read_bytes())

    def test_unknown_parent_is_not_a_move(self):
        from workbench.history import diff_snapshots
        old = {"thread": {"children": [{"id": "child", "parent_id": "a"}]}}
        new = {"thread": {"children": [{"id": "child", "parent_id": None}]}}
        self.assertEqual([], diff_snapshots(old, new))
