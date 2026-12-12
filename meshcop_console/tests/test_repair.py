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
