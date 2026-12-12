from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


APP_ROOT = Path(__file__).resolve().parents[1] / "app"


def _request(url: str, method: str = "GET", headers: dict[str, str] | None = None):
    request = Request(url, method=method, headers=headers or {})
    with urlopen(request, timeout=5) as response:
        return response.status, response.headers, response.read()


class AppServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        data = Path(self.temp.name)
        (data / "options.json").write_text('{"provider_mode":"fixture","retention":4}')
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        env = os.environ | {
            "PYTHONPATH": str(APP_ROOT),
            "MCC_DATA_ROOT": str(data),
            "MCC_OPTIONS_PATH": str(data / "options.json"),
            "MCC_DEV_ALLOW_LOCAL": "1",
        }
        script = (
            "from server import WorkbenchServer,WorkbenchState; "
            f"WorkbenchServer(('127.0.0.1',{self.port}),WorkbenchState()).serve_forever()"
        )
        self.process = subprocess.Popen(["python3", "-c", script], cwd=APP_ROOT, env=env)
        for _ in range(50):
            try:
                _request(self.url("health"))
                break
            except OSError:
                time.sleep(0.05)
        else:
            self.fail("App server did not start")

    def tearDown(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=5)
        self.temp.cleanup()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}/{path}"

    def json(self, path: str, method: str = "GET") -> dict:
        return json.loads(_request(self.url(path), method=method)[2])

    def test_ingress_assets_and_prefix(self) -> None:
        status, headers, body = _request(self.url(""), headers={"X-Forwarded-Prefix": "/api/hassio_ingress/example"})
        self.assertEqual(200, status)
        self.assertIn(b'<base href="/api/hassio_ingress/example/">', body)
        self.assertIn("frame-ancestors", headers["Content-Security-Policy"])
        self.assertGreater(len(_request(self.url("workbench.js"))[2]), 30000)

    def test_two_snapshot_incidents_stay_separate(self) -> None:
        first = self.json("api/snapshot")
        second = self.json("api/refresh", method="POST")
        history = self.json("api/history")
        self.assertEqual("fixture-1", first["snapshot_id"])
        self.assertEqual("fixture-2", second["snapshot_id"])
        self.assertEqual({"thread_parent_change", "matter_availability_failure"}, {row["kind"] for row in history["incidents"]})

    def test_export_is_redacted_and_changes_alias_salt(self) -> None:
        self.json("api/refresh", method="POST")
        first = self.json("api/export")
        second = self.json("api/export")
        text = json.dumps(first).lower()
        for planted in ("dataset", "pskc", "token", "password", "aa:00:00"):
            self.assertNotIn(planted, text)
        self.assertNotEqual(first["snapshot_id"], second["snapshot_id"])
        self.assertEqual(first["children"][0]["id"], first["correlations"][0]["thread_id"])

    def test_untrusted_peer_is_denied_by_default(self) -> None:
        import sys
        import threading
        from unittest.mock import patch
        sys.path.insert(0, str(APP_ROOT))
        import server
        with patch.object(server, "DEV_ALLOW_LOCAL", False), patch.object(server, "TRUSTED_PROXY", "192.0.2.1"):
            with server.WorkbenchServer(("127.0.0.1", 0), object()) as http:
                worker = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
                worker.start()
                try:
                    for path in ("api/snapshot", "api/history", "api/export", "api/refresh"):
                        with self.assertRaises(HTTPError) as error:
                            _request(f"http://127.0.0.1:{http.server_port}/{path}",
                                     "POST" if path.endswith("refresh") else "GET",
                                     {"X-Forwarded-For": "192.0.2.1"})
                        self.assertEqual(403, error.exception.code)
                        error.exception.close()
                finally:
                    http.shutdown()
                    worker.join()
        source = (APP_ROOT / "server.py").read_text()
        self.assertIn('MCC_TRUSTED_PROXY", "172.30.32.2"', source)
        self.assertIn("ingress_proxy_required", source)


if __name__ == "__main__":
    unittest.main()
