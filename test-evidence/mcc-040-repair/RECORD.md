# MCC-040-REPAIR local test record

Base: 2dd28fef03e696b13b2f44ad0ac9b17ac683b2f4b83d0a5ab79411e3261dc2ea
Branch: codex/mcc-040-repair
Execution: authorized spare Linux workstation. No production endpoints contacted.

Baseline: 22 unittest cases passed; existing Python Chromium acceptance passed.
Final: 33 unittest cases passed; expanded Python Chromium acceptance passed at 1440x1000 and 390x844.
Commands:
- python3 -m unittest discover -s meshcop_console/tests -v
- python3 meshcop_console/tests/ui/browser_acceptance.py
- python3 -m compileall -q meshcop_console/app meshcop_console/tests
- git diff --check

Contract references:
- matter-js/matterjs-server v1.5.5, a7922e85f4b94a5db94a1dbee1a02c685c2ec71d: docs/websockets_api.md, packages/ws-client/src/models/model.ts, docs/websocket-api-schema-changelog.md.
- openthread/ot-br-posix e1134a45e51714389beccdc9570c0d1d6b4654df: src/rest/openapi.yaml.
- Public Git repository uses SHA-256; historical handover repository uses SHA-1 and cannot fetch it. A separate Linux clone and isolated worktree were used.

Changes:
- Admit explicitly Thread Matter records; remove non-Thread demo records. Guard normalized history/export reads and keep legacy files intact.
- Separate fixture/live history into meshcop-thread-{mode}-history.json. Legacy files are read with filtering, never overwritten. Persistent removal of old files requires separate approval.
- Default to live mode without enabled providers; show unsupported configuration state.
- Parse authoritative graph nodes/connections, preserve scoped identities and direction metrics. Missing reverse measurements stay unknown.
- Keep bridge endpoints separate; retain numeric Thread diagnostics attributes. Graph timestamps are assembly times, not claimed measurement times.
- Stop routine active dataset/diagnostic collection. Correct explicit OTBR dataset endpoint to /node/dataset/active; passive polling reads node inventory.
- Bound repeated refresh with cooldown and failed-source backoff.
- Remove transformed zones, fix screen coordinate conversion and paused dragging. Add keyboard-accessible directional edge inspection.
- Generated screenshots contain synthetic inputs only.

Limits:
- No installed-app or live GL-S200, OTBR, Matter Server verification.
- No container build, deployment, push, restart or network mutations.
- Python browser suite ran; JavaScript/Puppeteer variant did not run.
- Full get_thread_diagnostics batches are not requested: upstream documents background radio collection even without force. Cached graph evidence and node diagnostic attributes are retained; full batches need an explicitly authorized collection design.
- OTBR neighbor/route collection remains unsupported in ordinary passive polling.
- Graph assembly time does not prove radio metric freshness; metric_observed_at is unknown.
- Existing administrator actions remain disabled by default and were not expanded or exercised on hardware.
- Screenshot review shows some dense graph labels can overlap; this repair does not provide collision-free label layout.
- Browser assertions cover desktop paused dragging and independent link directions, desktop/phone wheel controls, preserved paused positions, and empty live mode. Pointer dragging and background pan passed at both widths; native touch gestures remain untested.
- No claim of complete live topology or hardware feature parity.

Rollback: discard the isolated repair branch/worktree after retaining this commit and evidence. Original main and production remain unchanged.
