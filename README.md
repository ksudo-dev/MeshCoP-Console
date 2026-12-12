# Home Assistant MeshCoP Console App

MeshCoP Console is a Home Assistant App with an administrator-only ingress sidebar. It provides searchable Thread and Matter evidence, a custom topology, incident history, and redacted exports without requiring a Home Assistant Core restart.

![Synthetic Thread topology](meshcop_console/tests/ui/screenshots/desktop-topology.png)

## Modes

The App defaults to **live mode with no providers enabled**. Configure a provider to collect evidence, or explicitly select **fixture mode** for synthetic records that exercise:

- Router, child, Matter endpoint, source, and identity-correlation tables.
- A synchronized SVG topology and accessible table alternative.
- A source-aware inspector with timestamps, direction, confidence, and next checks.
- A two-snapshot incident where a Thread child changes parent while a separate Thread-backed Matter node becomes unavailable.
- Bounded history in the App's private data directory.
- Allowlisted exports with fresh per-file aliases.
- Desktop, phone, keyboard, and reduced-motion layouts.

Fixture mode does not contact a router, Thread network, Matter Server, or Matter fabric.

**Live mode** (`provider_mode: live`) polls read-only providers and correlates scoped network identities and extended addresses:

- **mDNS** — browses `_meshcop._udp` and `_trel._udp` for border routers and friendly names.
- **Matter Server** — cached topology, border routers, and reported Thread attributes over its WebSocket API. Normal polling does not force refresh or request diagnostic radio collection.
- **OTBR** — passive node inventory over the OTBR REST API. Dataset reads remain explicit administrator actions; ordinary polls never request a dataset.
- **GL.iNet S200** (optional, off by default) — status, neighbor, child, leader, and backbone-router data over its JSON-RPC API.

Every source is independently optional. A source that is absent or unreachable shows as missing in the UI; it never fails the App. Devices that stop reporting move to a stale/offline group instead of disappearing.

The topology is interactive: a physics layout with pause/resume, node dragging, pan and zoom, node search, hover link highlighting with RSSI / LQI / path-cost labels, and role shapes with leader, border-router, and Matter badges.

With `admin_tools` enabled, administrators also get a view-only network dataset panel (credentials masked until explicitly revealed), Thread joiner management, and Matter commissioning actions. Actions ask for confirmation and verify by re-reading state. Dataset editing is not supported.

## Install as a Home Assistant App

1. Open **Settings → Apps → App store → Repositories**.
2. Add `https://github.com/ksudo-dev/MeshCoP-Console`.
3. Install and start **MeshCoP Console**.
4. Open its Web UI or enable its **Thread + Matter** sidebar entry.

The App can be installed, started, stopped, and updated independently. A Home Assistant Core restart is not required.

## Security and privacy

- The App exposes no host port; its UI is served only through Home Assistant ingress.
- The sidebar is restricted to administrators.
- The Supervisor token remains in the backend and is never returned to browser code, logs, history, or exports.
- Network keys, PSKc values, and commissioner credentials are shown only in the on-demand admin panel, masked until revealed. They are never written to snapshots, history, logs, or exports.
- Exports are redacted, not anonymous. Review them before sharing.

## Tests

Run the standalone App tests from the repository root:

```sh
python3 -m unittest discover -s meshcop_console/tests -v && python3 -m compileall -q meshcop_console/app
```

## Remove it

Stop and uninstall the App from **Settings → Apps**. Removing it does not change the existing Matter fabric, Thread network, OTBR service, or router configuration.
