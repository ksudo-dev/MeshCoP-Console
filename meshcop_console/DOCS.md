# MeshCoP Console App

## Modes

New installs start in **live mode** with all providers off. Set `matter_server_url` to the WebSocket endpoint for your existing Matter Server to see its Thread devices. The App leaves your fabric in place. An existing installation keeps its saved mode until you change it.

Choose **fixture mode** for two synthetic snapshots. Refresh once to see a parent change and a separate Matter outage. Demo and live snapshots use separate files.

## Reading the map

The App matches a Matter endpoint to a Thread record only when the network and extended address agree. Bridge endpoints share a physical node. If two nodes claim the same identity, the inspector marks the match ambiguous.

Select a link to compare both directions. Unknown means the provider didn't report a measurement. The Matter graph timestamp tells you when the server assembled the graph. A radio measurement can be older.

Pause layout to move nodes by hand. The open panel checks the App cache every 15 seconds outside the Admin tab. Refit brings the nodes back into view. An unavailable provider retries independently.

## Configuration

- `provider_mode`: `fixture` or `live`.
- `retention`: number of local snapshots retained in the App's private `/data` directory, from 2 through 336. The App filters legacy history on read and leaves the original file in place.
- `mdns_enabled`: browse `_meshcop._udp` and `_trel._udp` for border routers (live mode).
- `matter_server_url`: Matter Server WebSocket URL, for example `ws://core-matter-server:5580/ws`. Leave empty to disable.
- `otbr_url`: OTBR REST base URL. Leave empty to disable.
- `gl_s200_enabled`: enable the optional GL.iNet S200 JSON-RPC source. Default off.
- `gl_s200_url`: S200 base URL, for example `http://192.168.8.1`.
- `gl_s200_sid`: S200 session id used for JSON-RPC calls. Stored as a password option; never shown in the UI, snapshots, or exports.
- `admin_tools`: enable the administrator tools tab (credential viewer, joiner management, Matter commissioning). Default off.
- `stale_after_seconds`: how long a device may go unreported before it moves to the stale/offline group.
- `poll_interval_seconds`: live polling interval in seconds. The server enforces a 15-second minimum.

## Admin tools

The credential viewer reads the active dataset from OTBR and/or the S200 on demand and shows it only in the admin panel, masked until you reveal a value. Credentials are never stored by the App and never appear in snapshots, history, logs, or exports. Joiner management and Matter commissioning actions ask for confirmation, execute, and verify by re-reading state. Dataset editing and propagation are not supported: the dataset is view-only.

## Security

The Web UI is available only through Home Assistant ingress and is restricted to administrators. The App exposes no host port and never sends the Supervisor token to the browser. Export uses an explicit allowlist and fresh per-export aliases.

## Recovery

Stop or uninstall the App to remove the runtime. Uninstalling deletes the App's private history when Home Assistant removes its data. It does not alter or repair any Thread network or Matter fabric.
