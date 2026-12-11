# MeshCoP Console App

## First milestone

This release is fixture-only. It provides the complete workbench UI, actual-format router and child tables, Matter correlation, a topology view, two-snapshot incident history, and redacted export. It does not query or modify your router, Thread network, Matter Server, or Matter fabric.

## Configuration

- `provider_mode`: `fixture` in this release.
- `retention`: number of local snapshots retained in the App's private `/data` directory, from 2 through 336.

## Security

The Web UI is available only through Home Assistant ingress and is restricted to administrators. The App exposes no host port, receives no router credentials, and never sends the Supervisor token to the browser. Export uses an explicit allowlist and fresh per-export aliases.

## Recovery

Stop or uninstall the App to remove the runtime. Uninstalling deletes the App's private history when Home Assistant removes its data. It does not alter or repair any Thread network or Matter fabric.
