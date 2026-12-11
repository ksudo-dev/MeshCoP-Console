# Home Assistant MeshCoP Console App

MeshCoP Console is a Home Assistant App with an administrator-only ingress sidebar. It provides searchable Thread and Matter evidence, a custom topology, incident history, and redacted exports without requiring a Home Assistant Core restart.

![Fixture topology view](test-evidence/workbench-desktop.png)

## First milestone

The current App runs in fixture mode only. Its synthetic records exercise:

- Router, child, Matter endpoint, source, and identity-correlation tables.
- A synchronized SVG topology and accessible table alternative.
- A source-aware inspector with timestamps, direction, confidence, and next checks.
- A two-snapshot incident where a Thread child changes parent while a separate Matter-over-Wi-Fi node fails.
- Bounded history in the App's private data directory.
- Allowlisted exports with fresh per-file aliases.
- Desktop, phone, keyboard, and reduced-motion layouts.

Fixture mode does not contact a router, Thread network, Matter Server, or Matter fabric.

## Install as a Home Assistant App

1. Open **Settings → Apps → App store → Repositories**.
2. Add `https://github.com/ksudo-dev/ha-meshcop-console`.
3. Install and start **MeshCoP Console**.
4. Open its Web UI or enable its **Thread + Matter** sidebar entry.

The App can be installed, started, stopped, and updated independently. A Home Assistant Core restart is not required.

## Security and privacy

- The App exposes no host port; its UI is served only through Home Assistant ingress.
- The sidebar is restricted to administrators.
- The Supervisor token remains in the backend and is never returned to browser code, logs, history, or exports.
- Network datasets, keys, PSKc values, joiner credentials, passwords, sessions, and tokens are excluded.
- Exports are redacted, not anonymous. Review them before sharing.

## Tests

Run the standalone App tests from the repository root:

```sh
python3 -m unittest discover -s meshcop_console/tests -v && python3 -m compileall -q meshcop_console/app
```

## Remove it

Stop and uninstall the App from **Settings → Apps**. Removing it does not change the existing Matter fabric, Thread network, OTBR service, or router configuration.
