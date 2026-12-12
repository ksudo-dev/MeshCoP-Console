from __future__ import annotations

import html
import json
import os
import threading
import time
from copy import deepcopy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from workbench.admin import AdminError, AdminService
from workbench.builder import build_live_snapshot, build_snapshot
from workbench.history import SnapshotHistory
from workbench.providers.gl_live import GlRpcClient, fetch_gl_fragment
from workbench.providers.matter_live import MatterServerClient, fetch_matter_fragment
from workbench.providers.mdns import fetch_mdns_fragment
from workbench.providers.otbr import OtbrClient, fetch_otbr_fragment
from workbench.redaction import sanitized_export


APP_ROOT = Path(__file__).resolve().parent
FIXTURE_ROOT = Path(os.environ.get("MCC_FIXTURE_ROOT", APP_ROOT / "fixtures"))
STATIC_ROOT = Path(os.environ.get("MCC_STATIC_ROOT", APP_ROOT / "static"))
DATA_ROOT = Path(os.environ.get("MCC_DATA_ROOT", "/data"))
OPTIONS_PATH = Path(os.environ.get("MCC_OPTIONS_PATH", DATA_ROOT / "options.json"))
TRUSTED_PROXY = os.environ.get("MCC_TRUSTED_PROXY", "172.30.32.2")
DEV_ALLOW_LOCAL = os.environ.get("MCC_DEV_ALLOW_LOCAL") == "1"
VERSION = "0.4.0"


def _read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def _option(options: dict, key: str, env_key: str, default):
    if key in options and options[key] is not None:
        return options[key]
    env_value = os.environ.get(env_key)
    if env_value is not None and env_value != "":
        return env_value
    return default


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if value is None:
        return default
    return bool(value)


def _as_int(value: object, default: int, low: int, high: int) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


class WorkbenchState:
    def __init__(self) -> None:
        options = _read_json(OPTIONS_PATH) if OPTIONS_PATH.exists() else {}
        self.mode = str(options.get("provider_mode", "live"))
        if self.mode not in ("fixture", "live"):
            raise ValueError(f"Unsupported provider_mode: {self.mode}")
        self.retention = max(2, min(336, int(options.get("retention", 48))))
        self.history_path = DATA_ROOT / f"meshcop-thread-{self.mode}-history.json"
        self.lock = Lock()
        legacy_path = DATA_ROOT / "meshcop-history.json"
        read_path = self.history_path if self.history_path.exists() else legacy_path
        saved = _read_json(read_path) if read_path.exists() else None
        if isinstance(saved, dict):
            snapshots = [s for s in saved.get("snapshots", []) if isinstance(s, dict)
                         and s.get("fixture_mode") is (self.mode == "fixture")]
            # Mixed legacy histories can reuse subject ids between modes.
            if len(snapshots) != len(saved.get("snapshots", [])):
                saved = {"snapshots": snapshots, "incidents": []}
        self.history = SnapshotHistory.restore(saved, self.retention)
        self.admin = self._build_admin(options)
        self._poll_counter = max((int(s["snapshot_id"][5:]) for s in self.history.snapshots
                                  if str(s.get("snapshot_id", "")).startswith("live-")
                                  and str(s["snapshot_id"])[5:].isdigit()), default=0)
        self._backoff = {}
        self._last_poll = 0.0
        self._retry_delay = 0
        prior = self.history.snapshots[-1].get("thread", {}) if self.history.snapshots else {}
        self._previous_devices: list[dict] = [r for kind in ("routers", "children", "stale_devices") for r in prior.get(kind, [])]
        if self.mode == "fixture":
            self._init_fixture()
        else:
            self._init_live(options)

    # -- fixture mode (unchanged behaviour) --------------------------------

    def _init_fixture(self) -> None:
        self.fixtures = [
            (
                _read_json(FIXTURE_ROOT / f"gl_snapshot_{index}.json"),
                _read_json(FIXTURE_ROOT / f"matter_snapshot_{index}.json"),
            )
            for index in (1, 2)
        ]
        if self.history.snapshots:
            self.snapshot = self.history.snapshots[-1]
            self.fixture_index = 1 if self.snapshot.get("snapshot_id") == "fixture-2" else 0
        else:
            self.fixture_index = 0
            self.snapshot = self._build_fixture(0)
            self.history.add(self.snapshot)
            self._persist()

    def _build_fixture(self, index: int) -> dict:
        gl_payload, matter_payload = self.fixtures[index]
        return build_snapshot(gl_payload, matter_payload, f"fixture-{index + 1}")

    # -- live mode -----------------------------------------------------------

    def _init_live(self, options: dict) -> None:
        self.mdns_enabled = _as_bool(_option(options, "mdns_enabled", "MCC_MDNS_ENABLED", False), False)
        self.mdns_seconds = _as_int(_option(options, "mdns_browse_seconds", "MCC_MDNS_SECONDS", 3), 3, 1, 10)
        self.stale_after = _as_int(
            _option(options, "stale_after_seconds", "MCC_STALE_AFTER", 900), 900, 60, 86400
        )
        self.poll_interval = _as_int(
            _option(options, "poll_interval_seconds", "MCC_POLL_INTERVAL", 60), 60, 15, 3600
        )
        matter_url = str(_option(options, "matter_server_url", "MCC_MATTER_URL", "") or "")
        otbr_url = str(_option(options, "otbr_url", "MCC_OTBR_URL", "") or "")
        gl_url = str(_option(options, "gl_s200_url", "MCC_GL_URL", "") or "")
        gl_enabled = _as_bool(_option(options, "gl_s200_enabled", "MCC_GL_ENABLED", False))
        gl_sid = str(_option(options, "gl_s200_sid", "MCC_GL_SID", "") or "")
        self.matter_client = MatterServerClient(matter_url) if matter_url else None
        self.otbr_client = OtbrClient(otbr_url) if otbr_url else None
        self.gl_client = GlRpcClient(gl_url, sid=gl_sid) if (gl_enabled and gl_url) else None
        self.snapshot = self._poll_live()
        if not any((self.matter_client, self.gl_client, self.otbr_client, self.mdns_enabled)):
            return
        self.history.add(self.snapshot)
        self._persist()
        self._poller = threading.Thread(target=self._poll_loop, daemon=True, name="mcc-poller")
        self._poller.start()

    def _poll_loop(self) -> None:
        while True:
            time.sleep(self._retry_delay or self.poll_interval)
            try:
                with self.lock:
                    if time.monotonic() - self._last_poll < self.poll_interval:
                        continue
                    self.snapshot = self._poll_live()
                    self.history.add(self.snapshot)
                    self._persist()
            except Exception:
                with self.lock:
                    self.snapshot["sources"] = [{**s, "status": "last_known", "detail": "Poll or storage failed"}
                                                for s in self.snapshot["sources"]]

    def _read_source(self, name, provider, fetch):
        now = time.monotonic()
        retry_at, delay, last = self._backoff.get(name, (0, self.poll_interval, None))
        if now < retry_at:
            return deepcopy(last)
        try:
            outcome = fetch()
        except Exception:
            # Keep the other providers usable and keep raw exception payloads out of history.
            outcome = {"source": {"id": name, "provider": provider, "status": "malformed",
                                  "detail": "Provider read failed", "observed_at": None}}
        source = outcome.get("fragment", outcome)["source"]
        if source["status"] in ("offline", "timeout", "access_denied", "unsupported", "malformed"):
            delay = min(3600, 2 * delay)
            source["retry_seconds"] = delay
            self._backoff[name] = (time.monotonic() + delay, delay, deepcopy(outcome))
        else:
            self._backoff.pop(name, None)
        return outcome

    def _poll_live(self) -> dict:
        fragments = []
        if self.mdns_enabled:
            fragments.append(self._read_source("mdns", "mdns", lambda: fetch_mdns_fragment(duration=float(self.mdns_seconds))))
        if self.otbr_client is not None:
            fragments.append(self._read_source("otbr", "otbr", lambda: fetch_otbr_fragment(self.otbr_client)))
        if self.gl_client is not None:
            fragments.append(self._read_source("gl-s200", "gl_s200", lambda: fetch_gl_fragment(self.gl_client)))
        matter = {"source": None, "nodes": []}
        if self.matter_client is not None:
            outcome = self._read_source("matter-server", "matter_server", lambda: fetch_matter_fragment(self.matter_client))
            fragments.append(outcome.get("fragment", outcome))
            matter = outcome.get("matter", matter)
        self._last_poll = time.monotonic()
        self._poll_counter += 1
        snapshot = build_live_snapshot(
            fragments,
            matter,
            f"live-{self._poll_counter}",
            stale_after_seconds=self.stale_after,
            previous_devices=self._previous_devices,
        )
        self._retry_delay = self.poll_interval
        thread = snapshot.get("thread", {})
        self._previous_devices = [
            *thread.get("routers", []),
            *thread.get("children", []),
            *thread.get("stale_devices", []),
        ]
        return snapshot

    # -- admin ----------------------------------------------------------------

    def _build_admin(self, options: dict) -> AdminService:
        enabled = _as_bool(_option(options, "admin_tools", "MCC_ADMIN_TOOLS", False))
        matter_url = str(_option(options, "matter_server_url", "MCC_MATTER_URL", "") or "")
        otbr_url = str(_option(options, "otbr_url", "MCC_OTBR_URL", "") or "")
        gl_url = str(_option(options, "gl_s200_url", "MCC_GL_URL", "") or "")
        gl_enabled = _as_bool(_option(options, "gl_s200_enabled", "MCC_GL_ENABLED", False))
        gl_sid = str(_option(options, "gl_s200_sid", "MCC_GL_SID", "") or "")
        return AdminService(
            enabled=enabled,
            gl_client=GlRpcClient(gl_url, sid=gl_sid) if (gl_enabled and gl_url) else None,
            otbr_client=OtbrClient(otbr_url) if otbr_url else None,
            matter_client=MatterServerClient(matter_url) if matter_url else None,
        )

    # -- shared -----------------------------------------------------------------

    def _persist(self) -> None:
        DATA_ROOT.mkdir(parents=True, exist_ok=True)
        temporary = self.history_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(self.history.serialize(), separators=(",", ":")), encoding="utf-8"
        )
        temporary.replace(self.history_path)

    def current(self) -> dict:
        with self.lock:
            return deepcopy(self.snapshot)

    def refresh(self) -> dict:
        with self.lock:
            if self.mode == "fixture":
                if self.fixture_index < len(self.fixtures) - 1:
                    self.fixture_index += 1
                    self.snapshot = self._build_fixture(self.fixture_index)
                    self.history.add(self.snapshot)
                    self._persist()
            elif self.snapshot.get("sources", [{}])[0].get("id") != "configuration" and time.monotonic() - self._last_poll >= (self._retry_delay or self.poll_interval):
                self.snapshot = self._poll_live()
                self.history.add(self.snapshot)
                self._persist()
            return deepcopy(self.snapshot)

    def history_bundle(self) -> dict:
        with self.lock:
            return self.history.serialize()

    def export(self) -> dict:
        with self.lock:
            return sanitized_export(self.snapshot, self.history.incidents, history=self.history.snapshots)


def _safe_base_path(value: str | None) -> str:
    if not value or not value.startswith("/") or any(char in value for char in "\r\n<>\""):
        return "/"
    return value.rstrip("/") + "/"


class WorkbenchHandler(BaseHTTPRequestHandler):
    server_version = f"MeshCoPConsole/{VERSION}"

    @property
    def state(self) -> WorkbenchState:
        return self.server.state  # type: ignore[attr-defined]

    def _trusted(self) -> bool:
        peer = self.client_address[0]
        return peer == TRUSTED_PROXY or (DEV_ALLOW_LOCAL and peer in {"127.0.0.1", "::1"})

    def _security_headers(self, content_type: str) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'self'")

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self._security_headers(content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, value: object) -> None:
        self._send_bytes(status, json.dumps(value, separators=(",", ":")).encode(), "application/json; charset=utf-8")

    def _deny_untrusted(self) -> bool:
        if self._trusted():
            return False
        self._send_json(HTTPStatus.FORBIDDEN, {"error": "ingress_proxy_required"})
        return True

    def _read_body_json(self, limit: int = 4096) -> dict | None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > limit:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "request_too_large"})
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"})
            return None
        if not isinstance(value, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json"})
            return None
        return value

    def do_GET(self) -> None:
        if self._deny_untrusted():
            return
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"status": "ok", "provider_mode": self.state.mode, "version": VERSION})
        elif path == "/api/snapshot":
            self._send_json(HTTPStatus.OK, self.state.current())
        elif path == "/api/history":
            self._send_json(HTTPStatus.OK, self.state.history_bundle())
        elif path == "/api/export":
            self._send_json(HTTPStatus.OK, self.state.export())
        elif path == "/api/admin/status":
            self._send_json(HTTPStatus.OK, self.state.admin.status())
        elif path == "/api/admin/dataset":
            self._admin_call(lambda: self.state.admin.dataset_view())
        elif path == "/api/admin/joiners":
            query = parse_qs(parts.query)
            source_id = (query.get("source") or ["gl-s200"])[0]
            self._admin_call(lambda: self.state.admin.list_joiners(source_id))
        elif path == "/workbench.js":
            self._send_bytes(HTTPStatus.OK, (STATIC_ROOT / "workbench.js").read_bytes(), "text/javascript; charset=utf-8")
        elif path == "/":
            prefix = self.headers.get("X-Forwarded-Prefix") or self.headers.get("X-Ingress-Path")
            base = html.escape(_safe_base_path(prefix), quote=True)
            body = (STATIC_ROOT / "index.html").read_text(encoding="utf-8").replace("{{BASE_PATH}}", base)
            self._send_bytes(HTTPStatus.OK, body.encode(), "text/html; charset=utf-8")
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def _admin_call(self, action) -> None:
        try:
            result = action()
        except AdminError as error:
            status = {
                "not_enabled": HTTPStatus.NOT_FOUND,
                "unsupported": HTTPStatus.BAD_REQUEST,
                "malformed": HTTPStatus.BAD_REQUEST,
                "access_denied": HTTPStatus.FORBIDDEN,
            }.get(error.status, HTTPStatus.BAD_GATEWAY)
            self._send_json(status, {"error": error.status, "detail": error.detail})
            return
        self._send_json(HTTPStatus.OK, result)

    def do_POST(self) -> None:
        if self._deny_untrusted():
            return
        path = urlsplit(self.path).path.rstrip("/")
        if path == "/api/refresh":
            if int(self.headers.get("Content-Length", "0") or 0) > 1024:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "request_too_large"})
                return
            self._send_json(HTTPStatus.OK, self.state.refresh())
            return
        if path in ("/api/admin/joiners", "/api/admin/matter"):
            body = self._read_body_json()
            if body is None:
                return
            if body.get("confirm") is not True:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "confirmation_required"})
                return
            if path == "/api/admin/joiners":
                action = str(body.get("action") or "")
                source_id = str(body.get("source_id") or "gl-s200")
                if action == "add":
                    self._admin_call(
                        lambda: self.state.admin.add_joiner(
                            source_id,
                            str(body.get("eui64") or ""),
                            str(body.get("pskd") or ""),
                            int(body.get("timeout") or 3600),
                        )
                    )
                elif action == "remove":
                    self._admin_call(
                        lambda: self.state.admin.remove_joiner(source_id, str(body.get("eui64") or ""))
                    )
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "unknown_action"})
            else:
                action = str(body.get("action") or "")
                if action == "open_window":
                    self._admin_call(
                        lambda: self.state.admin.matter_open_window(
                            int(body.get("node_id") or 0), int(body.get("timeout") or 300)
                        )
                    )
                elif action == "commission_with_code":
                    self._admin_call(
                        lambda: self.state.admin.matter_commission_with_code(str(body.get("code") or ""))
                    )
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "unknown_action"})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def log_message(self, format: str, *args: object) -> None:
        print(f"workbench_http peer={self.client_address[0]} status={args[1] if len(args) > 1 else '-'}")


class WorkbenchServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], state: WorkbenchState):
        super().__init__(address, WorkbenchHandler)
        self.state = state


def main() -> None:
    server = WorkbenchServer(("0.0.0.0", 8099), WorkbenchState())
    print("MeshCoP Console listening on ingress port 8099")
    server.serve_forever()


if __name__ == "__main__":
    main()
