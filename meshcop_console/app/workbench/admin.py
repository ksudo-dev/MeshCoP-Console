"""Admin tools: credential viewing and commissioning actions.

Two hard rules:

- Dataset credentials are fetched on demand for the credential viewer and
  returned only on the admin API response. They are never written into a
  snapshot, history, export, fixture, or log line.
- Every mutating action executes, then verifies by re-reading the target's
  state, and reports what the re-read actually showed. There is no dataset
  write path in this module at all: dataset editing and propagation are
  out of scope for this release.
"""
from __future__ import annotations

from typing import Any

from .models import norm_ext
from .providers.gl_live import GlRpcClient
from .providers.matter_live import MatterServerClient
from .providers.otbr import OtbrClient
from .providers.transport import TransportFailure


class AdminError(Exception):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class AdminService:
    def __init__(
        self,
        *,
        enabled: bool,
        gl_client: GlRpcClient | None = None,
        otbr_client: OtbrClient | None = None,
        matter_client: MatterServerClient | None = None,
    ) -> None:
        self.enabled = enabled
        self.gl_client = gl_client
        self.otbr_client = otbr_client
        self.matter_client = matter_client

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise AdminError("not_enabled", "admin_tools_disabled")

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "dataset_sources": [
                source_id
                for source_id, client in (("gl-s200", self.gl_client), ("otbr", self.otbr_client))
                if client is not None
            ],
            "joiner_sources": ["gl-s200"] if self.gl_client is not None else [],
            "matter_commissioning": self.matter_client is not None,
            "dataset_editing": False,
        }

    # -- credential viewer --------------------------------------------------

    def dataset_view(self) -> dict[str, Any]:
        self._require_enabled()
        views: list[dict[str, Any]] = []
        for source_id, client in (("otbr", self.otbr_client), ("gl-s200", self.gl_client)):
            if client is None:
                continue
            try:
                dataset = client.fetch_dataset()
            except TransportFailure as failure:
                views.append({"source_id": source_id, "status": failure.status, "detail": failure.detail, "dataset": None})
                continue
            if dataset is None:
                views.append({"source_id": source_id, "status": "malformed", "detail": "no_dataset_returned", "dataset": None})
            else:
                views.append({"source_id": source_id, "status": "ok", "detail": None, "dataset": dataset})
        return {"sources": views}

    # -- Thread joiners (GL-S200) -------------------------------------------

    def list_joiners(self, source_id: str) -> dict[str, Any]:
        self._require_enabled()
        client = self._joiner_client(source_id)
        try:
            joiners = client.list_joiners()
        except TransportFailure as failure:
            raise AdminError(failure.status, failure.detail) from failure
        for joiner in joiners:
            pskd = joiner.get("pskd")
            if isinstance(pskd, str) and pskd:
                joiner["pskd"] = "••••"  # joiner credentials stay masked in lists
        return {"source_id": source_id, "joiners": joiners}

    def add_joiner(self, source_id: str, eui64: str, pskd: str, timeout: int) -> dict[str, Any]:
        self._require_enabled()
        client = self._joiner_client(source_id)
        normalized = norm_ext(eui64)
        if normalized is None:
            raise AdminError("malformed", "invalid_eui64")
        if not pskd or not isinstance(pskd, str):
            raise AdminError("malformed", "invalid_pskd")
        try:
            client.add_joiner(normalized, pskd, max(1, min(86400, int(timeout))))
            after = client.list_joiners()
        except TransportFailure as failure:
            raise AdminError(failure.status, failure.detail) from failure
        verified = any(norm_ext(row.get("eui64")) == normalized for row in after)
        return {
            "ok": verified,
            "action": "add_joiner",
            "source_id": source_id,
            "eui64": normalized,
            "verified": verified,
            "detail": "joiner_present_after_add" if verified else "joiner_not_found_on_verify",
        }

    def remove_joiner(self, source_id: str, eui64: str) -> dict[str, Any]:
        self._require_enabled()
        client = self._joiner_client(source_id)
        normalized = norm_ext(eui64)
        if normalized is None:
            raise AdminError("malformed", "invalid_eui64")
        try:
            client.remove_joiner(normalized)
            after = client.list_joiners()
        except TransportFailure as failure:
            raise AdminError(failure.status, failure.detail) from failure
        verified = all(norm_ext(row.get("eui64")) != normalized for row in after)
        return {
            "ok": verified,
            "action": "remove_joiner",
            "source_id": source_id,
            "eui64": normalized,
            "verified": verified,
            "detail": "joiner_absent_after_remove" if verified else "joiner_still_present_on_verify",
        }

    def _joiner_client(self, source_id: str) -> GlRpcClient:
        if source_id == "gl-s200" and self.gl_client is not None:
            return self.gl_client
        raise AdminError("unsupported", f"joiners_not_supported_for:{source_id}")

    # -- Matter commissioning -------------------------------------------------

    def matter_open_window(self, node_id: int, timeout_seconds: int = 300) -> dict[str, Any]:
        self._require_enabled()
        if self.matter_client is None:
            raise AdminError("unsupported", "matter_server_not_configured")
        try:
            result = self.matter_client.open_commissioning_window(
                int(node_id), max(30, min(3600, int(timeout_seconds)))
            )
        except TransportFailure as failure:
            raise AdminError(failure.status, failure.detail) from failure
        return {
            "ok": True,
            "action": "open_commissioning_window",
            "source_id": "matter-server",
            "node_id": int(node_id),
            "verified": False,
            "detail": "window_open_command_accepted",
            "result": result if isinstance(result, (dict, list, str, int)) else str(result),
        }

    def matter_commission_with_code(self, code: str) -> dict[str, Any]:
        self._require_enabled()
        if self.matter_client is None:
            raise AdminError("unsupported", "matter_server_not_configured")
        if not code or not isinstance(code, str):
            raise AdminError("malformed", "invalid_setup_code")
        try:
            result = self.matter_client.commission_with_code(code.strip())
        except TransportFailure as failure:
            raise AdminError(failure.status, failure.detail) from failure
        node_id = result.get("node_id") if isinstance(result, dict) else None
        verified = False
        if node_id is not None:
            try:
                nodes = self.matter_client.command("get_nodes")
                entries = nodes if isinstance(nodes, list) else []
                verified = any(
                    isinstance(entry, dict) and str(entry.get("node_id")) == str(node_id)
                    for entry in entries
                )
            except TransportFailure:
                verified = False
        return {
            "ok": True,
            "action": "commission_with_code",
            "source_id": "matter-server",
            "node_id": node_id,
            "verified": verified,
            "detail": "node_present_after_commission" if verified else "commission_command_accepted_unverified",
        }
