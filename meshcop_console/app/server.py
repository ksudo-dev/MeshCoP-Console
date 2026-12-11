from __future__ import annotations

import html
import json
import os
from copy import deepcopy
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

from workbench.builder import build_snapshot
from workbench.history import SnapshotHistory
from workbench.redaction import sanitized_export


APP_ROOT = Path(__file__).resolve().parent
FIXTURE_ROOT = Path(os.environ.get("MCC_FIXTURE_ROOT", APP_ROOT / "fixtures"))
STATIC_ROOT = Path(os.environ.get("MCC_STATIC_ROOT", APP_ROOT / "static"))
DATA_ROOT = Path(os.environ.get("MCC_DATA_ROOT", "/data"))
OPTIONS_PATH = Path(os.environ.get("MCC_OPTIONS_PATH", DATA_ROOT / "options.json"))
TRUSTED_PROXY = os.environ.get("MCC_TRUSTED_PROXY", "172.30.32.2")
DEV_ALLOW_LOCAL = os.environ.get("MCC_DEV_ALLOW_LOCAL") == "1"


def _read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


class WorkbenchState:
    def __init__(self) -> None:
        options = _read_json(OPTIONS_PATH) if OPTIONS_PATH.exists() else {}
        if options.get("provider_mode", "fixture") != "fixture":
            raise ValueError("This App milestone supports provider_mode=fixture only")
        self.retention = max(2, min(336, int(options.get("retention", 48))))
        self.history_path = DATA_ROOT / "meshcop-history.json"
        self.lock = Lock()
        self.fixtures = [
            (
                _read_json(FIXTURE_ROOT / f"gl_snapshot_{index}.json"),
                _read_json(FIXTURE_ROOT / f"matter_snapshot_{index}.json"),
            )
            for index in (1, 2)
        ]
        saved = _read_json(self.history_path) if self.history_path.exists() else None
        self.history = SnapshotHistory.restore(saved, self.retention)
        if self.history.snapshots:
            self.snapshot = self.history.snapshots[-1]
            self.fixture_index = 1 if self.snapshot.get("snapshot_id") == "fixture-2" else 0
        else:
            self.fixture_index = 0
            self.snapshot = self._build(0)
            self.history.add(self.snapshot)
            self._persist()

    def _build(self, index: int) -> dict:
        gl_payload, matter_payload = self.fixtures[index]
        return build_snapshot(gl_payload, matter_payload, f"fixture-{index + 1}")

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
            if self.fixture_index < len(self.fixtures) - 1:
                self.fixture_index += 1
                self.snapshot = self._build(self.fixture_index)
                self.history.add(self.snapshot)
                self._persist()
            return deepcopy(self.snapshot)

    def history_bundle(self) -> dict:
        with self.lock:
            return self.history.serialize()

    def export(self) -> dict:
        with self.lock:
            return sanitized_export(self.snapshot, self.history.incidents)


def _safe_base_path(value: str | None) -> str:
    if not value or not value.startswith("/") or any(char in value for char in "\r\n<>\""):
        return "/"
    return value.rstrip("/") + "/"


class WorkbenchHandler(BaseHTTPRequestHandler):
    server_version = "MeshCoPConsole/0.3"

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

    def do_GET(self) -> None:
        if self._deny_untrusted():
            return
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"status": "ok", "provider_mode": "fixture"})
        elif path == "/api/snapshot":
            self._send_json(HTTPStatus.OK, self.state.current())
        elif path == "/api/history":
            self._send_json(HTTPStatus.OK, self.state.history_bundle())
        elif path == "/api/export":
            self._send_json(HTTPStatus.OK, self.state.export())
        elif path == "/workbench.js":
            self._send_bytes(HTTPStatus.OK, (STATIC_ROOT / "workbench.js").read_bytes(), "text/javascript; charset=utf-8")
        elif path == "/":
            prefix = self.headers.get("X-Forwarded-Prefix") or self.headers.get("X-Ingress-Path")
            base = html.escape(_safe_base_path(prefix), quote=True)
            body = (STATIC_ROOT / "index.html").read_text(encoding="utf-8").replace("{{BASE_PATH}}", base)
            self._send_bytes(HTTPStatus.OK, body.encode(), "text/html; charset=utf-8")
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_POST(self) -> None:
        if self._deny_untrusted():
            return
        path = urlsplit(self.path).path.rstrip("/")
        if path != "/api/refresh":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})
            return
        if int(self.headers.get("Content-Length", "0") or 0) > 1024:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "request_too_large"})
            return
        self._send_json(HTTPStatus.OK, self.state.refresh())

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
