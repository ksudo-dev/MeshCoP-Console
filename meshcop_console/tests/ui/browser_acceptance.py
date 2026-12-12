#!/usr/bin/env python3
"""Browser acceptance tests for the MeshCoP Console App UI.

Fixture-only, standard-library-only variant of browser_acceptance.mjs so it
can run on hosts that have Chromium and Python 3 but no Node/Puppeteer (for
example a Debian Home Assistant companion box). It starts the App server
locally with MCC_DEV_ALLOW_LOCAL=1 and a temporary data root, drives it
through a local proxy that emulates the Supervisor ingress layer (strips a
randomized prefix and sets X-Forwarded-Prefix), and talks to Chromium over
the DevTools protocol. No live router, Thread network, Matter Server, or
production Home Assistant is touched.

Run:
    MCC_CHROME=/usr/bin/chromium python3 browser_acceptance.py

MCC_CHROME defaults to /usr/bin/chromium, then /opt/meta-chromium/chrome,
then google-chrome.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent
APP_ROOT = UI_DIR.parents[1] / "app"
SHOT_DIR = UI_DIR / "screenshots"
FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"PASS {name}")
    else:
        print(f"FAIL {name} {detail}")
        FAILURES.append(name)


def wait_for(fn, timeout: float = 10.0, step: float = 0.1) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if fn():
                return True
        except Exception:
            pass
        time.sleep(step)
    return False


# --------------------------------------------------------------------------
# Minimal WebSocket client (RFC 6455) for the DevTools protocol.
# --------------------------------------------------------------------------
class WS:
    def __init__(self, url: str) -> None:
        rest = url.split("://", 1)[1]
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)), timeout=30)
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode())
        header = self._read_until(b"\r\n\r\n")
        if b" 101 " not in header.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"WebSocket handshake failed: {header[:120]!r}")

    def _read_exact(self, count: int) -> bytes:
        while len(self.buf) < count:
            chunk = self.sock.recv(262144)
            if not chunk:
                raise ConnectionError("socket closed")
            self.buf += chunk
        out, self.buf = self.buf[:count], self.buf[count:]
        return out

    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self.buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("socket closed during handshake")
            self.buf += chunk
        end = self.buf.index(marker) + len(marker)
        out, self.buf = self.buf[:end], self.buf[end:]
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
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + mask + masked)

    def _send_pong(self, payload: bytes) -> None:
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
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
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read_exact(length)))
            else:
                payload = self._read_exact(length)
            if opcode == 9:
                self._send_pong(payload)
                continue
            if opcode == 8:
                raise ConnectionError("websocket closed by peer")
            if opcode in (1, 2, 0):
                message += payload
                if fin:
                    return message.decode("utf-8", "replace")


class CDP:
    def __init__(self, url: str) -> None:
        self.ws = WS(url)
        self._id = 0
        self.events: list[dict] = []

    def send(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        call_id = self._id
        self.ws.send_text(json.dumps({"id": call_id, "method": method, "params": params or {}}))
        while True:
            message = json.loads(self.ws.recv_text())
            if message.get("id") == call_id:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error']}")
                return message.get("result", {})
            self.events.append(message)


# --------------------------------------------------------------------------
# Supervisor-ingress-emulating proxy.
# --------------------------------------------------------------------------
def make_proxy(prefix: str, upstream_port: int):
    class Handler(BaseHTTPRequestHandler):
        def _forward(self, method: str) -> None:
            if not self.path.startswith(prefix):
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length) if length else None
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in ("host", "x-forwarded-prefix", "content-length")}
            headers["X-Forwarded-Prefix"] = prefix
            if body:
                headers["Content-Length"] = str(len(body))
            conn = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=10)
            conn.request(method, self.path[len(prefix):] or "/", body=body, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in ("transfer-encoding", "connection"):
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._forward("GET")

        def do_POST(self) -> None:
            self._forward("POST")

        def log_message(self, *args) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def http_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read())


PRE = ("const panel=document.querySelector('meshcop-console-panel');"
       "const sr=panel.shadowRoot;"
       "const q=s=>sr.querySelector(s);"
       "const qa=s=>[...sr.querySelectorAll(s)];")


def main() -> int:
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    data_root = Path(tempfile.mkdtemp(prefix="tmw-ui-data-"))
    (data_root / "options.json").write_text('{"provider_mode":"fixture","retention":4}')
    server_port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCC_")}
    env.update({
        "PYTHONPATH": str(APP_ROOT),
        "MCC_DATA_ROOT": str(data_root),
        "MCC_OPTIONS_PATH": str(data_root / "options.json"),
        "MCC_DEV_ALLOW_LOCAL": "1",
    })
    script = (f"from server import WorkbenchServer,WorkbenchState; "
              f"WorkbenchServer(('127.0.0.1',{server_port}),WorkbenchState()).serve_forever()")
    server = subprocess.Popen([sys.executable, "-c", script], cwd=APP_ROOT, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    prefix = "/api/hassio_ingress/" + os.urandom(6).hex()
    proxy = make_proxy(prefix, server_port)
    proxy_port = proxy.server_address[1]
    import threading
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{proxy_port}"
    app_url = f"{origin}{prefix}/"

    chrome = os.environ.get("MCC_CHROME") or next(
        (p for p in ("/usr/bin/chromium", "/opt/meta-chromium/chrome", "google-chrome")
         if Path(p).exists() or p == "google-chrome"), "chromium")
    debug_port = free_port()
    user_data = tempfile.mkdtemp(prefix="tmw-ui-chrome-")
    browser_proc = subprocess.Popen(
        [chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
         "--disable-dev-shm-usage", f"--remote-debugging-port={debug_port}",
         f"--user-data-dir={user_data}", "--window-size=1440,1000", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        check("server starts", wait_for(
            lambda: http_json(f"http://127.0.0.1:{server_port}/health").get("status") == "ok"))
        version = None
        def _version():
            nonlocal version
            version = http_json(f"http://127.0.0.1:{debug_port}/json/version")
            return True
        if not wait_for(_version):
            check("chromium starts", False)
            return 1
        browser = CDP(version["webSocketDebuggerUrl"])
        targets = http_json(f"http://127.0.0.1:{debug_port}/json/list")
        page_info = next(t for t in targets if t["type"] == "page")
        page = CDP(page_info["webSocketDebuggerUrl"])

        def ev(expression: str):
            # Raw CDP evaluation has no implicit function wrapper, so give
            # every snippet one: top-level `return` is legal inside it.
            result = page.send("Runtime.evaluate", {
                "expression": f"(()=>{{{expression}}})()",
                "returnByValue": True, "awaitPromise": True})
            if "exceptionDetails" in result:
                raise RuntimeError(str(result["exceptionDetails"])[:300])
            return result.get("result", {}).get("value")

        def evp(body: str):
            return ev(PRE + body)

        page.send("Page.enable")
        page.send("Runtime.enable")
        page.send("Network.enable")
        page.send("Emulation.setDeviceMetricsOverride",
                  {"width": 1440, "height": 1000, "deviceScaleFactor": 1, "mobile": False})
        downloads = Path(tempfile.mkdtemp(prefix="tmw-ui-dl-"))
        browser.send("Browser.setDownloadBehavior",
                     {"behavior": "allow", "downloadPath": str(downloads), "eventsEnabled": True})
        page.send("Page.navigate", {"url": app_url})
        check("desktop: UI loads under randomized ingress prefix",
              wait_for(lambda: bool(evp("return Boolean(q('#refresh'));"))))
        check("desktop: base href carries the ingress prefix",
              ev("return document.baseURI;") == app_url)
        urls = [e["params"]["request"]["url"] for e in page.events
                if e.get("method") == "Network.requestWillBeSent"]
        check("desktop: no external requests",
              all(u.startswith(origin) or u.startswith("blob:") or u == "about:blank" for u in urls),
              ", ".join(u for u in urls if not u.startswith(origin)))
        check("desktop: inventory tables populated", bool(evp(
            "return qa('tr[data-kind=\"router\"]').length>0"
            "&&qa('tr[data-kind=\"child\"]').length>0"
            "&&qa('tr[data-kind=\"matter\"]').length>0;")))
        check("desktop: concise live-status region, workspace not aria-live", bool(evp(
            "const live=q('#live-status');"
            "return Boolean(live)&&live.getAttribute('role')==='status'"
            "&&live.textContent.trim().length>0&&live.textContent.trim().length<220"
            "&&q('.workspace').getAttribute('aria-live')===null;")))

        # Search caret preservation across re-rendering.
        evp("q('#search').focus(); return true;")
        page.send("Input.insertText", {"text": "sleepy"})
        evp("q('#search').setSelectionRange(2,2); return true;")
        page.send("Input.insertText", {"text": "X"})
        check("desktop: search caret preserved across render", bool(evp(
            "const i=q('#search'); return i.value==='slXeepy'&&i.selectionStart===3;")))
        evp("panel.query=''; panel.render(); return true;")

        check("desktop: status filter applies", bool(evp(
            "panel.statusFilter='ok'; panel.render();"
            "const ok=panel.rows('children').every(r=>r.status==='ok');"
            "panel.statusFilter='all'; panel.render(); return ok;")))
        order_a = evp("return panel.rows('children').map(r=>r.id);")
        # Focus first, like a real pointer/keyboard activation: a bare
        # synthetic .click() does not move focus in Chromium, and the
        # focus-preservation contract starts from the focused control.
        evp("const b=q('[data-sort-table=\"children\"][data-sort-key=\"child_id\"]'); b.focus(); b.click(); return true;")
        evp("const b=q('[data-sort-table=\"children\"][data-sort-key=\"child_id\"]'); b.focus(); b.click(); return true;")
        order_b = evp("return panel.rows('children').map(r=>r.id);")
        check("desktop: sorting reverses row order", order_b == list(reversed(order_a)),
              f"{order_a} vs {order_b}")
        check("desktop: focus stays on sort button after sorting", bool(evp(
            "return sr.activeElement&&sr.activeElement.dataset.sortTable==='children';")))

        def key(name: str, code: str, vk: int) -> None:
            page.send("Input.dispatchKeyEvent", {
                "type": "keyDown", "key": name, "code": code,
                "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk})
            page.send("Input.dispatchKeyEvent", {
                "type": "keyUp", "key": name, "code": code,
                "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk})

        child_id = evp("const r=q('tr[data-kind=\"child\"]'); r.focus(); return r.dataset.id;")
        key("Enter", "Enter", 13)
        check("desktop: inspector opens from keyboard",
              wait_for(lambda: bool(evp("return Boolean(q('.inspector.has-record'));"))))
        key("Escape", "Escape", 27)
        check("desktop: Escape closes inspector and restores focus to row", bool(evp(
            f"return panel.selected===null&&sr.activeElement&&sr.activeElement.dataset.id==={json.dumps(child_id)};")))
        evp("q('tr[data-kind=\"child\"]').click(); return true;")
        wait_for(lambda: bool(evp("return Boolean(q('#inspector-close'));")))
        evp("q('#inspector-close').click(); return true;")
        check("desktop: Back control closes inspector and restores focus", bool(evp(
            f"return panel.selected===null&&sr.activeElement&&sr.activeElement.dataset.id==={json.dumps(child_id)};")))

        evp("q('[data-tab=\"topology\"]').click(); return true;")
        check("desktop: topology renders nodes and table alternative", bool(evp(
            "return qa('.graph-node').length>0&&Boolean(q('.table-alternative table'));")))

        def mouse(type_: str, x: float, y: float, button: str = "none", buttons: int = 0) -> None:
            page.send("Input.dispatchMouseEvent",
                      {"type": type_, "x": x, "y": y, "button": button, "buttons": buttons})

        def node_center() -> dict:
            return evp("const r=q('.graph-node').getBoundingClientRect();"
                       "return {x:r.x+r.width/2,y:r.y+r.height/2};")

        # Physics layout: node transforms change while the sim runs.
        before = evp("return q('.graph-node').getAttribute('transform');")
        time.sleep(0.9)
        after = evp("return q('.graph-node').getAttribute('transform');")
        check("topology: physics layout moves nodes", before != after, f"{before} vs {after}")
        # Pause freezes the layout.
        evp("q('#topo-pause').click(); return true;")
        paused_a = evp("return q('.graph-node').getAttribute('transform');")
        time.sleep(0.6)
        paused_b = evp("return q('.graph-node').getAttribute('transform');")
        check("topology: pause stops the layout",
              paused_a == paused_b and bool(evp("return q('#topology-map').dataset.paused==='true';")),
              f"{paused_a} vs {paused_b}")
        peers_before = evp("return [...panel.topo.positions.entries()].slice(1);")
        # Dragging a node moves it and does not open the inspector.
        center = node_center()
        transform_before = evp("return q('.graph-node').getAttribute('transform');")
        mouse("mousePressed", center["x"], center["y"], "left", 1)
        for step in range(1, 6):
            mouse("mouseMoved", center["x"] + step * 16, center["y"] + step * 10, "left", 1)
        mouse("mouseReleased", center["x"] + 80, center["y"] + 50, "left", 0)
        transform_after = evp("return q('.graph-node').getAttribute('transform');")
        check("topology: drag moves the node", transform_before != transform_after,
              f"{transform_before} vs {transform_after}")
        check("topology: drag does not open the inspector", bool(evp(
            "return panel.selected===null;")))
        check("paused drag preserves other node positions", peers_before == evp("return [...panel.topo.positions.entries()].slice(1);"))
        pinned_before = evp("return [...panel.topo.positions.entries()];")
        evp("panel.render(); return true;")
        check("paused positions survive render", pinned_before == evp("return [...panel.topo.positions.entries()];"))
        check("moving zone rectangles removed", evp("return qa('.zones').length===0;"))
        # Hover highlights the node's links and dims the rest.
        evp("q('.graph-node').dispatchEvent(new MouseEvent('mouseenter')); return true;")
        check("topology: hover highlights links and dims others", bool(evp(
            "return qa('.edge.highlight').length>0&&qa('.graph-node.dim').length>0;")))
        evp("q('.graph-node').dispatchEvent(new MouseEvent('mouseleave')); return true;")
        # Zoom buttons drive the viewport transform.
        evp("q('#zoom-in').click(); return true;")
        check("topology: zoom in updates viewport", bool(evp(
            "return q('#zoom-level').textContent==='120%'"
            "&&q('#topo-viewport').getAttribute('transform').includes('scale(1.2');")))
        evp("q('#zoom-reset').click(); return true;")
        for width, height in ((1440, 1000), (390, 844)):
            page.send("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width == 390})
            before_tools = evp("const r=q('.topo-tools').getBoundingClientRect(); return [r.x,r.y,r.width,r.height];")
            evp("const s=q('#topology-map'); s.dispatchEvent(new WheelEvent('wheel',{deltaY:-100,bubbles:true})); return true;")
            after_tools = evp("const r=q('.topo-tools').getBoundingClientRect(); return [r.x,r.y,r.width,r.height];")
            check(f"{width}: controls stay fixed on wheel zoom", before_tools == after_tools)
            check(f"{width}: fixture has only Thread Matter nodes", evp("return panel.snapshot.matter.nodes.every(n=>n.transport==='thread');"))
            evp("q('#zoom-reset').click(); return true;")
            positions = evp("return [...panel.topo.positions.entries()];")
            evp("panel.snapshot.observed_at='synthetic-fresh-time'; panel.render(); return true;")
            check(f"{width}: paused refresh preserves positions", positions == evp("return [...panel.topo.positions.entries()];"))
            point = evp("q('#topology-map').scrollIntoView({block:'center'}); const r=q('#topology-map').getBoundingClientRect(); return {x:r.x+8,y:Math.max(0,r.y)+20};")
            tools_before_pan = evp("const r=q('.topo-tools').getBoundingClientRect(); return [r.x,r.y,r.width,r.height];")
            transform_before_pan = evp("return q('#topo-viewport').getAttribute('transform');")
            mouse("mousePressed", point["x"], point["y"], "left", 1)
            mouse("mouseMoved", point["x"]+30, point["y"]+20, "left", 1)
            mouse("mouseReleased", point["x"]+30, point["y"]+20, "left", 0)
            check(f"{width}: background pan moves only viewport", transform_before_pan != evp("return q('#topo-viewport').getAttribute('transform');") and tools_before_pan == evp("const r=q('.topo-tools').getBoundingClientRect(); return [r.x,r.y,r.width,r.height];"))
            evp("q('#zoom-reset').click(); return true;")
            drag_point = evp("const r=q('.graph-node > rect, .graph-node > circle, .graph-node > polygon').getBoundingClientRect(); return {x:r.x+r.width/2,y:r.y+r.height/2};")
            before_drag = evp("return [...panel.topo.positions.entries()];")
            mouse("mousePressed", drag_point["x"], drag_point["y"], "left", 1)
            mouse("mouseMoved", drag_point["x"]+18, drag_point["y"]+12, "left", 1)
            mouse("mouseReleased", drag_point["x"]+18, drag_point["y"]+12, "left", 0)
            after_drag = evp("return [...panel.topo.positions.entries()];")
            check(f"{width}: paused drag moves only selected node", before_drag[0] != after_drag[0] and before_drag[1:] == after_drag[1:])

            evp("q('#zoom-reset').click(); return true;")

        evp("panel._testOriginal=panel.snapshot; panel.snapshot=structuredClone(panel.snapshot); const [a,b]=panel.snapshot.thread.routers; panel.snapshot.thread.links=[{from_id:a.id,to_id:b.id,lqi:3,rssi_last:-44,source_id:'synthetic-direction',observed_at:'synthetic-time'},{from_id:b.id,to_id:a.id,strength:'unknown',source_id:'synthetic-direction',observed_at:'synthetic-time'}]; panel.render(); return true;")
        for index, expected in ((0, "RSSI -44"), (1, "Direction metrics unknown")):
            evp(f"const r=q('.table-alternative [data-kind=edge][data-id=\\\"{index}\\\"]'); r.focus(); r.click(); return true;")
            check(f"direction {index}: independent inspector", expected in evp("return q('.inspector').textContent;"))
            evp("q('#inspector-close').click(); return true;")
        evp("panel.snapshot=panel._testOriginal; delete panel._testOriginal; panel.render(); return true;")
        page.send("Emulation.setDeviceMetricsOverride", {"width":1440,"height":1000,"deviceScaleFactor":1,"mobile":False})
        # Search finds a node and marks it.
        evp("q('#topo-search').focus(); return true;")
        page.send("Input.insertText", {"text": "leader"})
        check("topology: search marks the matching node", bool(evp(
            "return qa('.graph-node.found').length===1;")))
        evp("panel.topo.search=''; return true;")
        evp("const n=q('.graph-node'); n.focus(); return true;")
        key("Enter", "Enter", 13)
        check("desktop: topology node opens inspector",
              wait_for(lambda: bool(evp("return Boolean(q('.inspector.has-record'));"))))
        key("Escape", "Escape", 27)
        evp("panel.snapshot.observed_at='2026-12-10T20:00:00Z';panel.render();q('#zoom-reset').focus();"
            "q('#zoom-reset').click();panel._topoHighlight(null);q('#topology-map').scrollIntoView({block:'center'});return true;")
        check("desktop: refit keeps every node in view", evp(
            "const frame=q('#topology-map').getBoundingClientRect();"
            "return qa('.graph-node').every(n=>{const r=n.getBoundingClientRect();"
            "return r.left>=frame.left && r.right<=frame.right && r.top>=frame.top && r.bottom<=frame.bottom;});"))
        shot = page.send("Page.captureScreenshot", {"format": "png"})
        (SHOT_DIR / "desktop-topology.png").write_bytes(base64.b64decode(shot["data"]))

        evp("q('[data-tab=\"history\"]').click(); return true;")
        check("desktop: history empty before refresh", bool(evp(
            "return q('.timeline').textContent.includes('No observed changes yet');")))
        evp("q('[data-tab=\"inventory\"]').click(); return true;")
        evp("q('#refresh').focus(); q('#refresh').click(); return true;")
        check("desktop: refresh advances to fixture snapshot 2",
              wait_for(lambda: evp("return panel.snapshot&&panel.snapshot.snapshot_id;") == "fixture-2"))
        check("desktop: focus returns to Refresh after refresh", bool(evp(
            "return sr.activeElement&&sr.activeElement.id==='refresh';")))
        shot = page.send("Page.captureScreenshot", {"format": "png"})
        (SHOT_DIR / "desktop-inventory.png").write_bytes(base64.b64decode(shot["data"]))
        evp("q('[data-tab=\"history\"]').click(); return true;")
        check("desktop: parent change and Matter failure stay separate incidents", bool(evp(
            "const kinds=new Set(panel.history.incidents.map(i=>i.kind));"
            "return kinds.has('thread_parent_change')&&kinds.has('matter_availability_failure')"
            "&&qa('.incident').length>=2;")))

        evp("q('#export').click(); return true;")
        download_path = downloads / "meshcop-console-redacted.json"
        check("export: download file created", wait_for(download_path.exists, timeout=8))
        if download_path.exists():
            text = download_path.read_text()
            data = json.loads(text)
            check("export: no planted secrets in download",
                  not any(s in text.lower() for s in
                          ("dataset", "pskc", "token", "password", "aa:00:00")))
            check("export: joins preserved inside the export",
                  data["children"][0]["id"] == data["correlations"][0]["thread_id"])
            check("export: success reported only after download created", bool(evp(
                "return panel.getAttribute('data-exported')==='true';")))

        # Phone viewport: inspector becomes an intentional bottom sheet.
        page.send("Emulation.setDeviceMetricsOverride",
                  {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True,
                   "screenWidth": 390, "screenHeight": 844})
        page.send("Emulation.setTouchEmulationEnabled", {"enabled": True})
        page.send("Page.navigate", {"url": app_url})
        check("phone: UI loads", wait_for(lambda: bool(evp("return Boolean(q('#refresh'));"))))
        evp("q('tr[data-kind=\"router\"]').click(); return true;")
        check("phone: inspector is a bottom sheet", wait_for(lambda: bool(evp(
            "const el=q('.inspector.has-record');"
            "return Boolean(el)&&getComputedStyle(el).position==='fixed';"))))
        shot = page.send("Page.captureScreenshot", {"format": "png"})
        (SHOT_DIR / "phone-inspector.png").write_bytes(base64.b64decode(shot["data"]))
        evp("q('#inspector-close').click(); q('[data-tab=topology]').click();"
            "if (!panel.topo.paused) q('#topo-pause').click();"
            "q('#zoom-reset').click(); q('#topology-map').scrollIntoView({block:'center'}); return true;")
        def touch(action, point=None):
            page.send("Input.dispatchTouchEvent", {"type": action, "touchPoints": [point] if point else []})
        def touch_center():
            return evp("const p=q('.graph-node').getScreenCTM();return {x:p.e,y:p.f};")
        first = touch_center()
        touch("touchStart", first)
        touch("touchEnd")
        check("phone: touch opens node inspector", wait_for(lambda: evp("return !!q('.inspector.has-record');"), timeout=2))
        evp("q('#inspector-close')?.click();q('#topology-map').scrollIntoView({block:'center'});return true;")
        first = touch_center()
        before = evp("return [...panel.topo.positions.entries()];")
        touch("touchStart", first)
        touch("touchMove", {"x": first["x"] + 26, "y": first["y"] + 16})
        touch("touchEnd")
        after = evp("return [...panel.topo.positions.entries()];")
        check("phone: paused touch drag keeps peer positions", before[0] != after[0] and before[1:] == after[1:])
        page.send("Emulation.setTouchEmulationEnabled", {"enabled": False})
        page.send("Emulation.setDeviceMetricsOverride",
                  {"width": 1440, "height": 1000, "deviceScaleFactor": 1, "mobile": False})

        evp("q('[data-tab=\"admin\"]').click(); return true;")
        check("admin: tab explains the disabled state when tools are off",
              wait_for(lambda: bool(evp(
                  "return q('.workspace').textContent.includes('Admin tools are off');"))))

        page.send("Emulation.setEmulatedMedia",
                  {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]})
        page.send("Page.reload")
        check("desktop: loads with reduced motion", wait_for(
            lambda: bool(evp("return Boolean(q('#refresh'));"))))
        server.terminate()
        server.wait(timeout=5)
        (data_root / "options.json").write_text('{"provider_mode":"live","mdns_enabled":false,"retention":4}')
        server = subprocess.Popen([sys.executable, "-c", script], cwd=APP_ROOT, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        check("empty live server starts", wait_for(lambda: http_json(f"http://127.0.0.1:{server_port}/health").get("status") == "ok"))
        for width, height in ((1440,1000),(390,844)):
            page.send("Emulation.setDeviceMetricsOverride", {"width":width,"height":height,"deviceScaleFactor":1,"mobile":width==390})
            page.send("Page.navigate", {"url":app_url})
            check(f"{width}: live mode has no fixture fallback", wait_for(lambda: bool(evp("return panel.snapshot?.fixture_mode===false && panel.snapshot.matter.nodes.length===0 && panel.snapshot.thread.routers.length===0;"))))
            check(f"{width}: live source explicitly unsupported", evp("return panel.snapshot.sources[0].status==='unsupported' && panel.history.snapshots.every(s=>s.fixture_mode===false);"))
            shot = page.send("Page.captureScreenshot", {"format":"png"})
            (SHOT_DIR / f"live-empty-{width}.png").write_bytes(base64.b64decode(shot["data"]))
        # Route synthetic server replies through the actual poll, merge, cache and ingress paths.
        server.terminate()
        server.wait(timeout=5)
        (data_root / "options.json").write_text(json.dumps({"provider_mode": "live", "retention": 4,
            "matter_server_url": "ws://example.invalid/ws", "poll_interval_seconds": 15}))
        fake = """
import sys, time
sys.path.insert(0, '../tests')
from test_repair import GRAPH, NODES
from server import MatterServerClient
def command(self, name, args=None):
    if name == 'get_nodes': return NODES
    if name == 'get_thread_border_routers': return []
    if name == 'get_network_topology' and args == {'refresh': False}:
        return dict(GRAPH, collected_at=int(time.time() * 1000))
    raise AssertionError(name)
MatterServerClient.command = command
"""
        server = subprocess.Popen([sys.executable, "-c", fake + script], cwd=APP_ROOT, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        check("synthetic provider server starts", wait_for(lambda: http_json(f"http://127.0.0.1:{server_port}/health").get("status") == "ok"))
        for width, height in ((1440, 1000), (390, 844)):
            page.send("Emulation.setDeviceMetricsOverride", {"width":width, "height":height, "deviceScaleFactor":1, "mobile":width==390})
            page.send("Page.navigate", {"url":app_url})
            check(f"{width}: schema 14 inventory through ingress", wait_for(lambda: evp(
                "return panel.snapshot?.matter?.nodes.length===4 && panel.snapshot.thread.stale_devices.length===1;")))
            evp("q('[data-tab=topology]').click();if (!panel.topo.paused) q('#topo-pause').click();return true;")
            evp("q('.edge').focus();return true;")
            key("Enter", "Enter", 13)
            check(f"{width}: keyboard inspector shows missing reverse and time basis", evp(
                "const text=q('.inspector').textContent;return text.includes('RSSI -44') && text.includes('Direction metrics unknown') && text.includes('Graph assembled');"))
            evp("q('#inspector-close')?.click();return true;")
            if width == 1440:
                before = evp("return [...panel.topo.positions.entries()];")
                initial = evp("return panel.snapshot.snapshot_id;")
                check("paused layout receives an automatic live cache update", wait_for(
                    lambda: evp("return panel.snapshot.snapshot_id;") != initial, timeout=34, step=0.5))
                check("automatic update keeps paused coordinates", before == evp("return [...panel.topo.positions.entries()];"))
                evp("panel._realCall=panel._call;panel._call=async()=>{throw Error()};return panel._syncEvidence();")
                check("read failure labels retained data", evp("return !!q('.error') && panel.snapshot.matter.nodes.length===4;"))
                evp("panel._call=panel._realCall;return panel._syncEvidence();")
                check("cache recovers after failed read", evp("return !q('.error');"))
    finally:
        browser_proc.terminate()
        proxy.shutdown()
        server.terminate()
        server.wait(timeout=5)
        browser_proc.wait(timeout=5)
        import shutil
        shutil.rmtree(data_root)
        shutil.rmtree(user_data)
        shutil.rmtree(downloads)

    print(f"\n{len(FAILURES)} FAILURES: {'; '.join(FAILURES)}" if FAILURES
          else "\nALL BROWSER CHECKS PASSED")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
