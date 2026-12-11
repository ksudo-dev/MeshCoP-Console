# MeshCoP Console App

## Modes

In **fixture mode** (the default) the App serves synthetic records: the complete workbench UI, actual-format router and child tables, Matter correlation, an interactive topology view, two-snapshot incident history, and redacted export. It does not query or modify your router, Thread network, Matter Server, or Matter fabric.

In **live mode** the App polls read-only providers and correlates them on extended address. Friendly names from mDNS win over generic labels, and devices that stop reporting move to a stale/offline group instead of disappearing. Every source is independently optional: an absent or unreachable source shows as missing in the UI and never fails the App.

## Configuration

- `provider_mode`: `fixture` or `live`.
- `retention`: number of local snapshots retained in the App's private `/data` directory, from 2 through 336.
- `mdns_enabled`: browse `_meshcop._udp` and `_trel._udp` for border routers (live mode).
- `matter_server_url`: Matter Server WebSocket URL, for example `ws://core-matter-server:5580/ws`. Leave empty to disable.
- `otbr_url`: OTBR REST base URL. Leave empty to disable.
- `gl_s200_enabled`: enable the optional GL.iNet S200 JSON-RPC source. Default off.
- `gl_s200_url`: S200 base URL, for example `http://192.168.8.1`.
- `gl_s200_sid`: S200 session id used for JSON-RPC calls. Stored as a password option; never shown in the UI, snapshots, or exports.
- `admin_tools`: enable the administrator tools tab (credential viewer, joiner management, Matter commissioning). Default off.
- `stale_after_seconds`: how long a device may go unreported before it moves to the stale/offline group.
- `poll_interval_seconds`: live polling interval.

## Admin tools

The credential viewer reads the active dataset from OTBR and/or the S200 on demand and shows it only in the admin panel, masked until you reveal a value. Credentials are never stored by the App and never appear in snapshots, history, logs, or exports. Joiner management and Matter commissioning actions ask for confirmation, execute, and verify by re-reading state. Dataset editing and propagation are not supported: the dataset is view-only.

## Security

The Web UI is available only through Home Assistant ingress and is restricted to administrators. The App exposes no host port and never sends the Supervisor token to the browser. Export uses an explicit allowlist and fresh per-export aliases.

## Recovery

Stop or uninstall the App to remove the runtime. Uninstalling deletes the App's private history when Home Assistant removes its data. It does not alter or repair any Thread network or Matter fabric.
