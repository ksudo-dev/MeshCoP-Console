# Changelog

## 0.4.0

- Add live read providers: mDNS border-router discovery (`_meshcop._udp` and `_trel._udp`), Matter Server WebSocket, OTBR REST, and an optional GL.iNet S200 JSON-RPC source. Each source is independently optional; an unreachable source shows as missing instead of failing the App.
- Correlate sources on extended address. Friendly names from mDNS win over generic labels, and devices that stop reporting move to a stale/offline group instead of disappearing.
- Make the topology interactive: physics layout with pause/resume, node dragging, pan and zoom, node search, hover link highlighting with RSSI / LQI / path-cost labels, and role shapes with leader, border-router, and Matter badges.
- Add administrator tools (opt-in): a view-only network dataset panel with masked credentials and explicit reveal, Thread joiner management, and Matter commissioning actions. Every action asks for confirmation and verifies by re-reading state. Dataset editing is not included.
- Credentials never appear in snapshots, history, exports, or logs.

## 0.3.0

- Ship as a Home Assistant App with ingress and an administrator-only sidebar entry.
- Add a standalone fixture backend with bounded persistent history.
- Keep refresh, topology, incident separation, and redacted export independent of Marketplace custom integrations.
