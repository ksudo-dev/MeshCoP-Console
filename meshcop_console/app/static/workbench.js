const esc = (value) => String(value ?? "—")
  .replaceAll("&", "&amp;")
  .replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;")
  .replaceAll('"', "&quot;")
  .replaceAll("'", "&#039;");

const display = (value, suffix = "") => value === null || value === undefined || value === ""
  ? "Unknown"
  : `${value}${suffix}`;

const statusLabel = (status) => ({
  ok: "Reported",
  matched: "Verified match",
  ambiguous: "Ambiguous",
  unmapped: "Unmapped",
  thread_only: "Thread only",
  offline: "Offline",
  stale: "Stale evidence",
  partial: "Partial evidence",
  last_known: "Last known",
  unknown: "Unknown",
  unsupported: "Unsupported",
  not_enabled: "Not enabled",
  not_verified: "Not verified",
  access_denied: "Access denied",
  timeout: "Timed out",
  malformed: "Malformed response",
}[status] || String(status || "unknown").replaceAll("_", " "));

class MeshCoPConsolePanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._loadedEntry = null;
    this.snapshot = null;
    this.history = { snapshots: [], incidents: [] };
    this.tab = "inventory";
    this.query = "";
    this.sourceFilter = "all";
    this.statusFilter = "all";
    this.selected = null;
    this.sort = { table: "children", key: "id", direction: 1 };
    this.zoom = 1;
    this._statusMessage = "";
    this._exportError = null;
    this._origin = null;
    this.topo = {
      positions: new Map(),
      velocities: new Map(),
      paused: false,
      hoverId: null,
      search: "",
      transform: { x: 0, y: 0, k: 1 },
      raf: null,
      drag: null,
      pan: null,
      suppressClickId: null,
    };
    this.adminStatus = null;
    this.adminDataset = null;
    this.adminJoiners = null;
    this.adminMessage = "";
    this.armedAction = null;
    this.revealed = new Set();
    this.adminForm = { eui64: "", pskd: "", timeout: 3600, nodeId: "", code: "" };
    this._onKeyDown = (event) => {
      if (event.key === "Escape" && this.selected) {
        event.preventDefault();
        this.closeInspector();
      }
    };
  }

  set narrow(value) {
    this.toggleAttribute("narrow", Boolean(value));
  }

  connectedCallback() {
    // App ingress mode only: this UI never touches parent Home Assistant
    // objects, the hass connection, or any token. All data comes from the
    // App's own relative API routes under the ingress prefix.
    this._config = { entry_id: "app" };
    this.removeEventListener("keydown", this._onKeyDown);
    this.addEventListener("keydown", this._onKeyDown);
    this.render();
    this._maybeLoad();
    this._timer = setInterval(() => this._syncEvidence(), 15000);
  }

  disconnectedCallback() {
    clearInterval(this._timer);
    cancelAnimationFrame(this.topo.raf);
    this.topo.raf = null;
    this.removeEventListener("keydown", this._onKeyDown);
  }

  async _call(type, payload = {}) {
    const action = type.split("/").pop();
    const routes = {
      snapshot: ["api/snapshot", "GET"],
      history: ["api/history", "GET"],
      refresh: ["api/refresh", "POST"],
      export: ["api/export", "GET"],
    };
    const route = routes[action];
    if (!route) throw new Error(`Unsupported App action: ${action}`);
    return this._api(route[0], route[1]);
  }

  async _api(path, method = "GET", body = null) {
    const options = { method, headers: { Accept: "application/json" } };
    if (body !== null) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    const contentType = response.headers.get("content-type") || "";
    if (!contentType.includes("application/json")) throw new Error("Workbench backend returned an unexpected response");
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || data.error || `HTTP ${response.status}`);
    return data;
  }

  async _maybeLoad() {
    const entryId = this._config?.entry_id;
    if (!this.isConnected || !entryId || this._loadedEntry === entryId) return;
    this._loadedEntry = entryId;
    try {
      const [snapshot, history] = await Promise.all([
        this._call("meshcop_console/snapshot", { entry_id: entryId }),
        this._call("meshcop_console/history", { entry_id: entryId }),
      ]);
      this.snapshot = snapshot;
      this.history = history;
      this._statusMessage = this._summarize("Loaded");
      this.render();
      this._loadAdminStatus();
    } catch (error) {
      this.snapshot = { error: String(error) };
      this.render();
    }
  }

  async _syncEvidence() {
    const busy = () => !this.isConnected || document.hidden || this.tab === "admin" ||
      this.topo.drag || this.topo.pan || this._refreshing;
    if (busy() || this._syncing || !this.snapshot || this.snapshot.fixture_mode) return;
    this._syncing = true;
    const previous = this.snapshot;
    try {
      const next = await this._call("meshcop_console/snapshot");
      if (next.fixture_mode !== false) throw new Error("Live data unavailable");
      const changed = JSON.stringify(previous) !== JSON.stringify(next);
      if (!changed && !this._syncError) return;
      const history = changed ? await this._call("meshcop_console/history") : this.history;
      if (busy() || this.snapshot !== previous) return;
      this.snapshot = next;
      this.history = history;
      this._syncError = false;
      this._statusMessage = this._summarize("Updated");
      this.render();
    } catch {
      if (!busy() && this.snapshot === previous && !this._syncError) {
        this._syncError = true;
        this.render();
      }
    } finally {
      this._syncing = false;
    }
  }

  _summarize(verb) {
    if (!this.snapshot || this.snapshot.error) return "";
    const routers = this.snapshot.thread?.routers?.length || 0;
    const children = this.snapshot.thread?.children?.length || 0;
    const matter = this.snapshot.matter?.nodes?.length || 0;
    const incidents = this.history?.incidents?.length || 0;
    return `${verb} snapshot ${this.snapshot.snapshot_id || ""}: ${routers} routers, ${children} children, ${matter} Matter endpoints, ${incidents} incidents.`.replace("  ", " ");
  }

  async refreshEvidence() {
    if (this._refreshing) return;
    this._refreshing = true;
    const entryId = this._config.entry_id;
    const button = this.shadowRoot.getElementById("refresh");
    if (button) { button.disabled = true; button.textContent = "Refreshing…"; }
    try {
      const next = await this._call("meshcop_console/refresh", { entry_id: entryId });
      this.history = await this._call("meshcop_console/history", { entry_id: entryId });
      this.snapshot = next;
      this._syncError = false;
      this._statusMessage = this._summarize("Refreshed to");
      this.render();
      // The button disables itself while the reload runs, which drops
      // focus before render-preservation can capture it; return focus
      // to the control that started the refresh explicitly.
      queueMicrotask(() => this.shadowRoot.getElementById("refresh")?.focus({ preventScroll: true }));
    } catch (error) {
      this._syncError = true;
      this.render();
      queueMicrotask(() => this.shadowRoot.getElementById("refresh")?.focus({ preventScroll: true }));
    } finally {
      this._refreshing = false;
    }
  }

  async exportData() {
    const button = this.shadowRoot.getElementById("export");
    if (button) { button.disabled = true; button.textContent = "Preparing export…"; }
    try {
      const data = await this._call("meshcop_console/export", { entry_id: this._config.entry_id });
      const text = JSON.stringify(data, null, 2);
      const url = URL.createObjectURL(new Blob([text], { type: "application/json" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = "meshcop-console-redacted.json";
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      // Success is reported only after the download has been created.
      this.removeAttribute("data-export-error");
      this.setAttribute("data-exported", "true");
      this._exportError = null;
      this._statusMessage = "Redacted export downloaded.";
    } catch (error) {
      this.removeAttribute("data-exported");
      this.setAttribute("data-export-error", "true");
      this._exportError = `Export failed: ${error?.message || error}. The on-screen snapshot was not changed; try Refresh, then Export again.`;
      this._statusMessage = "Export failed.";
    }
    this.render();
  }

  async _loadAdminStatus() {
    try {
      this.adminStatus = await this._api("api/admin/status");
      if (this.tab === "admin") this.render();
    } catch {
      this.adminStatus = { enabled: false, unavailable: true };
    }
  }

  async loadDataset() {
    try {
      this.adminDataset = await this._api("api/admin/dataset");
      this.adminMessage = "Credentials loaded from the configured border routers. They are shown only here and are never exported.";
    } catch (error) {
      this.adminMessage = `Credential load failed: ${error?.message || error}`;
    }
    this.render();
  }

  async loadJoiners() {
    try {
      this.adminJoiners = await this._api("api/admin/joiners?source=gl-s200");
      this.adminMessage = "";
    } catch (error) {
      this.adminMessage = `Joiner list failed: ${error?.message || error}`;
    }
    this.render();
  }

  async adminAction(action, body) {
    if (this.armedAction !== action) {
      this.armedAction = action;
      this.adminMessage = "Confirm the action: press the same button again to execute it.";
      this.render();
      return;
    }
    this.armedAction = null;
    try {
      const path = action.startsWith("joiner") ? "api/admin/joiners" : "api/admin/matter";
      const result = await this._api(path, "POST", { ...body, confirm: true });
      this.adminMessage = result.verified
        ? `${result.action} completed and verified by re-reading the device.`
        : `${result.action} accepted by the device (${result.detail || "not verified"}).`;
      if (action.startsWith("joiner")) {
        this.adminJoiners = await this._api("api/admin/joiners?source=gl-s200");
      }
    } catch (error) {
      this.adminMessage = `Action failed: ${error?.message || error}`;
    }
    this.render();
  }

  rows(kind) {
    if (!this.snapshot) return [];
    const collections = {
      sources: this.snapshot.sources || [],
      routers: this.snapshot.thread?.routers || [],
      children: this.snapshot.thread?.children || [],
      matter: this.snapshot.matter?.nodes || [],
      correlations: this.snapshot.correlations || [],
    };
    let rows = collections[kind] || [];
    const q = this.query.trim().toLowerCase();
    if (q) rows = rows.filter((row) => JSON.stringify(row).toLowerCase().includes(q));
    if (this.sourceFilter !== "all") rows = rows.filter((row) => row.source_id === this.sourceFilter || row.id === this.sourceFilter);
    if (this.statusFilter !== "all") rows = rows.filter((row) => row.status === this.statusFilter);
    if (this.sort.table === kind) {
      rows = [...rows].sort((a, b) => String(a[this.sort.key] ?? "").localeCompare(String(b[this.sort.key] ?? ""), undefined, { numeric: true }) * this.sort.direction);
    }
    return rows;
  }

  setSort(table, key) {
    if (this.sort.table === table && this.sort.key === key) this.sort.direction *= -1;
    else this.sort = { table, key, direction: 1 };
    this.render();
  }

  select(kind, id) {
    this.selected = { kind, id, edgeKey: kind === "edge" ? this._topoGraph?.edges[Number(id)]?.key : null };
    this._origin = { kind, id };
    this.render();
    queueMicrotask(() => this.shadowRoot.querySelector(".inspector")?.focus());
  }

  closeInspector() {
    if (!this.selected) return;
    const origin = this._origin;
    this.selected = null;
    this.render();
    queueMicrotask(() => {
      const target = origin
        ? this.shadowRoot.querySelector(`[data-kind="${origin.kind}"][data-id="${CSS.escape(origin.id)}"]`)
        : null;
      target?.focus?.();
    });
  }

  _captureFocus() {
    const active = this.shadowRoot.activeElement;
    if (!active || active.classList?.contains("inspector")) return null;
    const state = {};
    if (active.id) state.id = active.id;
    if (active.dataset?.tab) state.tab = active.dataset.tab;
    if (active.dataset?.sortTable) { state.sortTable = active.dataset.sortTable; state.sortKey = active.dataset.sortKey; }
    if (active.dataset?.kind && active.dataset?.id) { state.kind = active.dataset.kind; state.rowId = active.dataset.id; }
    if (typeof active.selectionStart === "number") {
      state.selectionStart = active.selectionStart;
      state.selectionEnd = active.selectionEnd;
    }
    return Object.keys(state).length ? state : null;
  }

  _restoreFocus(state) {
    if (!state) return;
    let target = null;
    if (state.id) target = this.shadowRoot.getElementById(state.id);
    if (!target && state.tab) target = this.shadowRoot.querySelector(`[data-tab="${state.tab}"]`);
    if (!target && state.sortTable) target = this.shadowRoot.querySelector(`[data-sort-table="${state.sortTable}"][data-sort-key="${state.sortKey}"]`);
    if (!target && state.kind) target = this.shadowRoot.querySelector(`[data-kind="${state.kind}"][data-id="${CSS.escape(state.rowId)}"]`);
    if (!target) return;
    target.focus({ preventScroll: true });
    if (typeof state.selectionStart === "number" && typeof target.setSelectionRange === "function") {
      try { target.setSelectionRange(state.selectionStart, state.selectionEnd); } catch { /* non-text control */ }
    }
  }

  selectedRecord() {
    if (!this.selected || !this.snapshot) return null;
    const all = [
      ...(this.snapshot.sources || []).map((row) => ({ ...row, _kind: "source" })),
      ...(this.snapshot.thread?.routers || []).map((row) => ({ ...row, _kind: "router" })),
      ...(this.snapshot.thread?.children || []).map((row) => ({ ...row, _kind: "child" })),
      ...(this.snapshot.thread?.stale_devices || []).map((row) => ({ ...row, _kind: "last known" })),
      ...(this.snapshot.matter?.nodes || []).map((row) => ({ ...row, _kind: "matter" })),
    ];
    if (this.selected.kind === "edge") {
      const edges = this.graphModel().edges;
      const e = edges.find((item) => item.key === this.selected.edgeKey);
      if (!e) return null;
      const reverse = edges.find((item) => item.from.id === e.to.id && item.to.id === e.from.id && item.source === e.source);
      const record = {id: e.key, _kind: "edge", label: e.from.label + " → " + e.to.label,
        direction: e.from.id + " → " + e.to.id, metrics: e.label, source: e.source,
        observed_at: e.observed_at, status: e.type, time_basis: e.basis};
      if (e.type !== "inferred" && e.type !== "bridge") {
        record.reverse_direction = e.to.id + " → " + e.from.id;
        record.reverse_metrics = reverse?.label || "Direction metrics unknown";
        record.reverse_status = reverse?.type || "unknown";
        record.reverse_timestamp = reverse?.observed_at;
      }
      return record;
    }
    return all.find((row) => row.id === this.selected.id) || null;
  }

  render() {
    const focusState = this._captureFocus();
    this.shadowRoot.innerHTML = `<style>${this.styles()}</style>${this.shell()}`;
    this.bindEvents();
    this._restoreFocus(focusState);
  }

  shell() {
    if (!this.snapshot) return `<main><div class="loading" role="status">Loading Thread and Matter evidence…</div></main>`;
    if (this.snapshot.error) return `<main><div class="error" role="alert"><strong>Workbench unavailable</strong><br>${esc(this.snapshot.error)}</div></main>`;
    const network = this.snapshot.thread?.network || {};
    const fixtureMode = this.snapshot.fixture_mode !== false;
    const alerts = (this.snapshot.sources || []).filter((source) => source.status !== "ok");
    return `
      <main>
        <header class="topbar">
          <div>
            <p class="eyebrow">${fixtureMode ? "SYNTHETIC DEMO MODE" : "LIVE READ-ONLY MODE"} · CUSTOM UI</p>
            <h1>MeshCoP Console</h1>
            <p class="subtitle">${esc(display(network.name))} · Partition ${esc(display(network.partition_id))} · Channel ${esc(display(network.channel))}</p>
          </div>
          <div class="actions">
            <button id="refresh" class="secondary" title="${fixtureMode ? "Advance to the next sanitized fixture snapshot" : "Reload admitted cached and local-read evidence"}">${fixtureMode ? "Refresh fixture" : "Refresh evidence"}</button>
            <button id="export" class="primary">Export redacted</button>
          </div>
        </header>
        <div id="live-status" class="visually-hidden" role="status" aria-live="polite">${esc(this._statusMessage)}</div>
        ${this._syncError ? '<div class="error" role="alert">Refresh failed. Showing last known evidence.</div>' : ""}
        ${this._exportError ? `<div class="export-error" role="alert">${esc(this._exportError)}</div>` : ""}
        <nav class="tabs" aria-label="Workbench views">
          ${this.tabButton("inventory", "Inventory")}
          ${this.tabButton("topology", "Topology")}
          ${this.tabButton("history", "History")}
          ${this.tabButton("admin", "Admin")}
        </nav>
        ${alerts.length ? `<section class="provider-alert" role="status"><strong>${alerts.length} evidence source${alerts.length === 1 ? "" : "s"} need attention.</strong><span>Device state is not inferred from a provider outage. Inspect the source cards below.</span></section>` : ""}
        ${this.filters()}
        <div class="layout">
          <section class="workspace">
            ${this.tab === "inventory" ? this.inventory() : ""}
            ${this.tab === "topology" ? this.topology() : ""}
            ${this.tab === "history" ? this.historyView() : ""}
            ${this.tab === "admin" ? this.adminView() : ""}
          </section>
          ${this.inspector()}
        </div>
      </main>`;
  }

  tabButton(id, label) {
    return `<button class="tab ${this.tab === id ? "active" : ""}" data-tab="${id}" aria-current="${this.tab === id ? "page" : "false"}">${label}</button>`;
  }

  filters() {
    const sources = this.snapshot.sources || [];
    return `<section class="filterbar" aria-label="Filters">
      <label class="search"><span>Search</span><input id="search" type="search" value="${esc(this.query)}" placeholder="Device, role, status, RLOC…"></label>
      <label><span>Source</span><select id="source-filter"><option value="all">All sources</option>${sources.map((s) => `<option value="${esc(s.id)}" ${this.sourceFilter === s.id ? "selected" : ""}>${esc(s.provider)}</option>`).join("")}</select></label>
      <label><span>Status</span><select id="status-filter"><option value="all">All states</option>${["ok", "offline", "stale", "partial", "last_known", "ambiguous", "unmapped"].map((s) => `<option value="${s}" ${this.statusFilter === s ? "selected" : ""}>${esc(statusLabel(s))}</option>`).join("")}</select></label>
      <div class="timestamp"><span>Snapshot</span><strong>${esc(this.snapshot.observed_at)}</strong></div>
    </section>`;
  }

  inventory() {
    const routers = this.snapshot.thread?.routers || [];
    const children = this.snapshot.thread?.children || [];
    const matter = this.snapshot.matter?.nodes || [];
    const correlations = this.snapshot.correlations || [];
    const warnings = [...routers, ...children, ...(this.snapshot.thread?.stale_devices || [])].filter((r) => ["stale", "partial", "offline", "last_known"].includes(r.status)).length;
    const unavailable = matter.filter((r) => r.available === false).length;
    return `
      <section class="cards" aria-label="Snapshot summary">
        ${this.card("Routers", routers.length, this.snapshot.fixture_mode ? "Synthetic demo records" : "Reported records")}
        ${this.card("Children", children.length, `${children.filter((r) => r.sleepy === true).length} confirmed sleepy`)}
        ${this.card("Matter endpoints", matter.length, matter.length ? `${unavailable} unavailable · ${matter.filter((r) => r.available == null).length} unknown` : "No Thread endpoints reported")}
        ${this.card("Verified joins", correlations.filter((r) => r.status === "matched").length, `${warnings} stale, offline or partial Thread rows`)}
      </section>
      ${this.sourceStrip()}
      ${this.stalePanel()}
      <section class="panel"><div class="panelhead"><div><p class="eyebrow">THREAD</p><h2>Router table</h2></div><span>${this.rows("routers").length} records</span></div>${this.routerTable()}</section>
      <section class="panel"><div class="panelhead"><div><p class="eyebrow">THREAD</p><h2>Child table</h2></div><span>Sleepy devices are not judged by quick reachability</span></div>${this.childTable()}</section>
      <section class="panel"><div class="panelhead"><div><p class="eyebrow">MATTER SERVER EVIDENCE</p><h2>Matter endpoints</h2></div><span>Fabric preserved; no second controller</span></div>${this.matterTable()}</section>
      <section class="panel"><div class="panelhead"><div><p class="eyebrow">CROSS-LAYER</p><h2>Identity decisions</h2></div><span>Names, IPs, RSSI and RLOC16 never confirm identity</span></div>${this.correlationTable()}</section>`;
  }

  card(label, value, detail) {
    return `<article class="card"><span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(detail)}</small></article>`;
  }

  sourceStrip() {
    return `<section class="sources" aria-label="Evidence sources">${this.rows("sources").map((source) => `<button class="source" data-kind="source" data-id="${esc(source.id)}"><span class="state ${esc(source.status)}" aria-hidden="true"></span><span><strong>${esc(source.provider)}</strong><small>${esc(statusLabel(source.status))} · ${esc(source.source_method || "method unknown")} · ${esc(source.effect_class || "effect unknown")}</small><small>${esc(display(source.observed_at))}</small></span></button>`).join("")}</section>`;
  }

  header(table, key, label) {
    const active = this.sort.table === table && this.sort.key === key;
    const order = active ? (this.sort.direction === 1 ? "ascending" : "descending") : "none";
    return `<th aria-sort="${order}"><button data-sort-table="${table}" data-sort-key="${key}">${esc(label)}${active ? (this.sort.direction === 1 ? " ↑" : " ↓") : ""}</button></th>`;
  }

  routerTable() {
    const rows = this.rows("routers");
    return `<div class="tablewrap"><table><thead><tr>${this.header("routers", "router_id", "Router ID")}<th>RLOC16</th>${this.header("routers", "role", "Role")}<th>Next hop</th><th>Path cost</th><th>LQI in / out</th><th>RSSI mean / last</th><th>Margin</th><th>Age</th><th>Source time</th></tr></thead><tbody>${rows.map((r) => `<tr tabindex="0" data-kind="router" data-id="${esc(r.id)}"><td>${esc(display(r.router_id ?? r.id))}</td><td><code>${esc(display(r.rloc16))}</code></td><td>${this.badge(r.role)}</td><td>${esc(display(r.next_hop))}</td><td>${esc(display(r.path_cost))}</td><td>${esc(display(r.link_quality_in))} / ${esc(display(r.link_quality_out))}</td><td>${esc(display(r.rssi_mean, " dBm"))} / ${esc(display(r.rssi_last, " dBm"))}</td><td>${esc(display(r.link_margin, " dB"))}</td><td>${esc(display(r.age, " s"))}</td><td>${esc(display(r.observed_at))}</td></tr>`).join("") || this.emptyRow(10)}</tbody></table></div>`;
  }

  childTable() {
    const rows = this.rows("children");
    return `<div class="tablewrap"><table><thead><tr>${this.header("children", "child_id", "Child ID")}<th>RLOC16</th><th>Parent</th><th>Mode</th><th>Sleepy</th><th>Timeout / poll</th><th>LQI</th><th>RSSI mean / last</th><th>Margin</th><th>Age</th><th>State</th></tr></thead><tbody>${rows.map((r) => `<tr tabindex="0" data-kind="child" data-id="${esc(r.id)}"><td>${esc(display(r.child_id ?? r.id))}</td><td><code>${esc(display(r.rloc16))}</code></td><td>${esc(display(r.parent_id))}</td><td>${esc(display(r.mode))}</td><td>${r.sleepy === true ? "Yes" : r.sleepy === false ? "No" : "Unknown"}</td><td>${esc(display(r.timeout, " s"))} / ${esc(display(r.poll_period, " ms"))}</td><td>${esc(display(r.link_quality_in))}</td><td>${esc(display(r.rssi_mean, " dBm"))} / ${esc(display(r.rssi_last, " dBm"))}</td><td>${esc(display(r.link_margin, " dB"))}</td><td>${esc(display(r.age, " s"))}</td><td>${this.badge(r.status)}</td></tr>`).join("") || this.emptyRow(11)}</tbody></table></div>`;
  }

  matterTable() {
    const rows = this.rows("matter");
    return `<div class="tablewrap"><table><thead><tr>${this.header("matter", "node_id", "Node")}<th>Endpoint</th><th>Name</th><th>Transport</th><th>Device type</th><th>Available</th><th>Commissioning</th><th>Software</th><th>Last event</th><th>Errors</th></tr></thead><tbody>${rows.map((r) => `<tr tabindex="0" data-kind="matter" data-id="${esc(r.id)}"><td>${esc(r.node_id)}</td><td>${esc(r.endpoint)}</td><td>${esc(r.ha_name)}</td><td>${this.badge(r.transport)}</td><td>${esc(r.device_type)}</td><td>${this.badge(r.status)}</td><td>${esc(r.commissioning_state)}</td><td>${esc(display(r.software_version))}</td><td>${esc(display(r.last_event))}</td><td>${esc(r.attribute_errors?.join(", ") || "Unknown / not reported")}</td></tr>`).join("") || this.emptyRow(10)}</tbody></table></div>`;
  }

  correlationTable() {
    const rows = this.rows("correlations");
    return `<div class="tablewrap"><table><thead><tr><th>Decision</th><th>Thread record</th><th>Matter endpoint</th><th>Evidence</th><th>Reason</th></tr></thead><tbody>${rows.map((r) => `<tr><td>${this.badge(r.status)}</td><td>${esc(display(r.thread_id))}</td><td>${esc(display(r.matter_id))}</td><td>${esc(r.evidence?.join(" + ") || "None")}</td><td>${esc(r.reason)}</td></tr>`).join("") || this.emptyRow(5)}</tbody></table></div>`;
  }

  emptyRow(columns) {
    return `<tr><td colspan="${columns}" class="empty">No records match the current filters.</td></tr>`;
  }

  badge(status) {
    const normalized = String(status || "unknown").toLowerCase().replaceAll(" ", "_");
    return `<span class="badge ${esc(normalized)}">${esc(statusLabel(normalized))}</span>`;
  }

  topology() {
    const graph = this.graphModel();
    this._topoGraph = graph;
    this._topoSeed(graph);
    const t = this.topo.transform;
    const paused = this.topo.paused;
    return `<section class="panel topology-panel">
      <div class="panelhead"><div><p class="eyebrow">CUSTOM TOPOLOGY</p><h2>Evidence map</h2></div>
      <div class="topo-tools">
        <label class="topo-search"><span class="visually-hidden">Find a node</span><input id="topo-search" type="search" placeholder="Find node…" value="${esc(this.topo.search)}"></label>
        <button id="topo-pause" aria-pressed="${paused}" data-paused="${paused}">${paused ? "Resume layout" : "Pause layout"}</button>
        <div class="zoom" aria-label="Map zoom"><button id="zoom-out" aria-label="Zoom out">−</button><output id="zoom-level">${Math.round(t.k * 100)}%</output><button id="zoom-in" aria-label="Zoom in">+</button><button id="zoom-reset">Refit</button></div>
      </div></div>
      <div class="legend"><span><i class="line strong"></i>Observed good</span><span><i class="line weak"></i>Observed weak</span><span><i class="line unknown"></i>Unknown quality</span><span><i class="line inferred"></i>Cross-layer association</span><span><i class="nodekey router"></i>Router</span><span><i class="nodekey child"></i>Child</span><span><i class="nodekey matter"></i>Matter endpoint</span><span>Drag nodes · drag background to pan · scroll to zoom · hover a node for its links</span></div>
      <div class="mapwrap">
        <svg id="topology-map" viewBox="0 0 1120 650" role="group" aria-labelledby="map-title map-desc" data-paused="${paused}">
          <title id="map-title">Thread and Matter evidence topology</title>
          <desc id="map-desc">Interactive physics map. Drag nodes, pan and zoom. Every node and relationship is also available in the synchronized tables.</desc>
          <defs><filter id="glow"><feGaussianBlur stdDeviation="5" result="blur"/><feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>
          <g id="topo-viewport" transform="translate(${t.x} ${t.y}) scale(${t.k})">
          <g class="edges">${graph.edges.map((edge, index) => this.edgeSvg(edge, index)).join("")}</g>
          <g class="nodes">${graph.nodes.map((node) => this.nodeSvg(node)).join("")}</g>
          </g>
        </svg>
      </div>
      <p class="mapnote">Edges show reported neighbor, parent, or explicit scoped identity evidence. No guessed mesh links. Hover a node to highlight its connections with RSSI / LQI / path cost; select a node for the full record.</p>
      <details class="table-alternative"><summary>Open topology table alternative</summary>${this.topologyAlternative(graph)}</details>
    </section>`;
  }

  graphModel() {
    const routers = this.snapshot.thread?.routers || [];
    const children = this.snapshot.thread?.children || [];
    const links = this.snapshot.thread?.links || [];
    const routes = this.snapshot.thread?.routes || [];
    const matter = this.snapshot.matter?.nodes || [];
    const correlations = this.snapshot.correlations || [];
    const nodes = [];
    const byId = new Map();
    const addNode = (row, kind, label) => {
      const node = { ...row, kind, label };
      nodes.push(node); byId.set(row.id, node);
      return node;
    };
    routers.forEach((row) => addNode(row, "router", row.name || `${row.role || "Unknown"} · ${row.router_id == null ? row.id : "R" + row.router_id}`));
    children.forEach((row) => addNode(row, "child", row.name || `Child ${row.child_id ?? row.id}${row.sleepy ? " · sleepy" : ""}`));
    (this.snapshot.thread?.stale_devices || []).forEach((row) => addNode(row, row.sleepy != null || row.child_id != null ? "child" : "router", row.name || row.id));
    matter.filter((row) => row.transport === "thread").forEach((row) => addNode(row, "matter", `${row.ha_name} · EP${row.endpoint}`));
    const linkLabel = (parts) => parts.filter((part) => part !== null && part !== undefined && part !== "").join(" · ");
    const edges = [];
    const seenPairs = new Set();
    const pushEdge = (from, to, type, label, source, observed_at, basis = "Provider observation") => {
      if (!from || !to || from === to) return;
      if (!["strong", "medium", "weak", "none", "bridge", "inferred"].includes(type)) type = "unknown";
      const key = JSON.stringify([from.id, to.id, source]);
      if (seenPairs.has(key)) return;
      seenPairs.add(key);
      edges.push({ from, to, type, label, source, observed_at, basis, key });
    };
    links.forEach((link) => {
      const from = byId.get(link.from_id);
      const to = byId.get(link.to_id);
      const weak = (link.lqi !== null && link.lqi !== undefined && link.lqi <= 1) || (link.rssi_last !== null && link.rssi_last !== undefined && link.rssi_last <= -85);
      pushEdge(from, to, link.strength || (weak ? "weak" : "unknown"), linkLabel([
        link.rssi_last !== null && link.rssi_last !== undefined ? `RSSI ${link.rssi_last} dBm` : (link.rssi_mean !== null && link.rssi_mean !== undefined ? `RSSI ${link.rssi_mean} dBm` : null),
        link.lqi !== null && link.lqi !== undefined ? `LQI ${link.lqi}` : (link.lqi_in !== null && link.lqi_in !== undefined ? `LQI in ${link.lqi_in}` : null),
        link.lqi_out !== null && link.lqi_out !== undefined ? `out ${link.lqi_out}` : null,
        link.link_margin !== null && link.link_margin !== undefined ? `margin ${link.link_margin} dB` : null,
        link.path_cost !== null && link.path_cost !== undefined ? `cost ${link.path_cost}` : null,
      ]) || "Direction metrics unknown", link.source_id, link.observed_at,
      link.timestamp_kind === "graph_assembled" ? "Graph assembled · measurement time unknown" : link.timestamp_kind === "cache_read" ? "Cache read · measurement time unknown" : "Provider observation");
    });
    children.forEach((row) => {
      const child = byId.get(row.id);
      const parent = byId.get(row.parent_id);
      pushEdge(parent, child, row.link_quality_in == null ? "unknown" : row.link_quality_in <= 1 ? "weak" : "strong", linkLabel([`LQI ${display(row.link_quality_in)}`, row.rssi_last !== null && row.rssi_last !== undefined ? `${row.rssi_last} dBm` : null]), row.source_id, row.observed_at);
    });
    routes.forEach((row) => {
      pushEdge(byId.get(row.from_id), byId.get(row.to_id), row.link_quality_in == null ? "unknown" : row.link_quality_in <= 1 ? "weak" : "strong", `LQI ${display(row.link_quality_in)}`, row.source_id, row.observed_at);
    });
    correlations.filter((row) => row.status === "matched").forEach((row) => {
      pushEdge(byId.get(row.thread_id), byId.get(row.matter_id), "inferred", "Scoped identity match", "cross-layer", this.snapshot.observed_at);
    });
    matter.filter((row) => row.bridge_parent_node_id).forEach((row) => {
      const parent = matter.find((candidate) => candidate.node_id === row.bridge_parent_node_id && candidate.endpoint === 0);
      if (parent) pushEdge(byId.get(parent.id), byId.get(row.id), "bridge", "Bridge endpoint", row.source_id, row.observed_at);
    });
    return { nodes, edges };
  }

  _topoSeed(graph) {
    const center = { x: 560, y: 300 };
    const known = new Set(graph.nodes.map((node) => node.id));
    for (const id of [...this.topo.positions.keys()]) {
      if (!known.has(id) && (!this.topo.paused || this.topo.positions.size > 2048)) { this.topo.positions.delete(id); this.topo.velocities.delete(id); }
    }
    graph.nodes.forEach((node, index) => {
      if (!this.topo.positions.has(node.id)) {
        const angle = (index / Math.max(1, graph.nodes.length)) * Math.PI * 2;
        const ring = node.kind === "matter" ? 230 : 165;
        this.topo.positions.set(node.id, {
          x: center.x + Math.cos(angle) * ring * 1.35,
          y: center.y + Math.sin(angle) * ring,
        });
        this.topo.velocities.set(node.id, { x: 0, y: 0 });
      }
      const position = this.topo.positions.get(node.id);
      node.x = position.x;
      node.y = position.y;
    });
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches && !this.topo._motionChecked) {
      this.topo.paused = true;
    }
    this.topo._motionChecked = true;
  }

  _topoStart() {
    if (this.topo.raf !== null || this.topo.paused) return;
    const step = () => {
      this.topo.raf = null;
      const svg = this.shadowRoot.getElementById("topology-map");
      if (!svg || !svg.isConnected || this.tab !== "topology" || this.topo.paused) return;
      this._topoTick();
      this.topo.raf = requestAnimationFrame(step);
    };
    this.topo.raf = requestAnimationFrame(step);
  }

  _topoTick() {
    const graph = this._topoGraph;
    if (!graph) return;
    const edgeElements = this.shadowRoot.querySelectorAll(".edge");
    const positions = this.topo.positions;
    const velocities = this.topo.velocities;
    const nodes = graph.nodes;
    const center = { x: 560, y: 300 };
    if (!this.topo.paused) {
    for (let i = 0; i < nodes.length; i++) {
      const a = nodes[i];
      const pa = positions.get(a.id);
      const va = velocities.get(a.id);
      if (!pa || !va) continue;
      for (let j = i + 1; j < nodes.length; j++) {
        const b = nodes[j];
        const pb = positions.get(b.id);
        const vb = velocities.get(b.id);
        if (!pb || !vb) continue;
        let dx = pa.x - pb.x;
        let dy = pa.y - pb.y;
        let distanceSq = dx * dx + dy * dy;
        if (distanceSq < 1) { dx = (i - j) || 1; dy = 1; distanceSq = 2; }
        const force = Math.min(2600 / distanceSq, 1.6);
        const distance = Math.sqrt(distanceSq);
        const fx = (dx / distance) * force;
        const fy = (dy / distance) * force;
        va.x += fx; va.y += fy;
        vb.x -= fx; vb.y -= fy;
      }
      va.x += (center.x - pa.x) * 0.0016;
      va.y += (center.y - pa.y) * 0.0016;
    }
    graph.edges.forEach((edge) => {
      const pa = positions.get(edge.from.id);
      const pb = positions.get(edge.to.id);
      const va = velocities.get(edge.from.id);
      const vb = velocities.get(edge.to.id);
      if (!pa || !pb || !va || !vb) return;
      const rest = edge.type === "inferred" || edge.type === "bridge" ? 230 : 165;
      const dx = pb.x - pa.x;
      const dy = pb.y - pa.y;
      const distance = Math.max(24, Math.hypot(dx, dy));
      const force = (distance - rest) * 0.012;
      const fx = (dx / distance) * force;
      const fy = (dy / distance) * force;
      va.x += fx; va.y += fy;
      vb.x -= fx; vb.y -= fy;
    });
    }
    nodes.forEach((node) => {
      const position = positions.get(node.id);
      const velocity = velocities.get(node.id);
      if (!position || !velocity) return;
      if (!this.topo.paused && this.topo.drag?.id !== node.id) {
        velocity.x *= 0.86;
        velocity.y *= 0.86;
        position.x += velocity.x;
        position.y += velocity.y;
      }
      node.x = position.x;
      node.y = position.y;
      const element = this.shadowRoot.querySelector(`.graph-node[data-id="${CSS.escape(node.id)}"]`);
      if (element) element.setAttribute("transform", `translate(${position.x} ${position.y})`);
    });
    graph.edges.forEach((edge, index) => {
      const element = edgeElements[index];
      if (!element) return;
      const line = element.querySelector("line");
      const labelGroup = element.querySelector(".edge-label");
      if (line) { line.setAttribute("x1", edge.from.x); line.setAttribute("y1", edge.from.y); line.setAttribute("x2", edge.to.x); line.setAttribute("y2", edge.to.y); }
      if (labelGroup) labelGroup.setAttribute("transform", `translate(${(edge.from.x + edge.to.x) / 2} ${(edge.from.y + edge.to.y) / 2})`);
    });
  }

  _topoPoint(event) {
    const svg = this.shadowRoot.getElementById("topology-map");
    const viewport = this.shadowRoot.getElementById("topo-viewport");
    if (!svg || !viewport) return null;
    const point = svg.createSVGPoint();
    point.x = event.clientX;
    point.y = event.clientY;
    const ctm = viewport.getScreenCTM();
    if (!ctm) return null;
    return point.matrixTransform(ctm.inverse());
  }

  _topoRefit() {
    const nodes = this._topoGraph?.nodes || [];
    if (!nodes.length) return;
    const xs = nodes.map(n => n.x), ys = nodes.map(n => n.y);
    const left = Math.min(...xs), right = Math.max(...xs);
    const top = Math.min(...ys), bottom = Math.max(...ys);
    const k = Math.min(2, 1120 / (right - left + 240), 650 / (bottom - top + 160));
    this.topo.transform = {x: 560 - (left + right) * k / 2, y: 315 - (top + bottom) * k / 2, k};
    this._topoApplyTransform();
  }

  _topoApplyTransform() {
    const viewport = this.shadowRoot.getElementById("topo-viewport");
    const t = this.topo.transform;
    if (viewport) viewport.setAttribute("transform", `translate(${t.x} ${t.y}) scale(${t.k})`);
    const output = this.shadowRoot.getElementById("zoom-level");
    if (output) output.textContent = `${Math.round(t.k * 100)}%`;
  }

  _topoHighlight(nodeId) {
    this.topo.hoverId = nodeId;
    const graph = this._topoGraph;
    if (!graph) return;
    const neighbors = new Set();
    if (nodeId) {
      neighbors.add(nodeId);
      graph.edges.forEach((edge) => {
        if (edge.from.id === nodeId) neighbors.add(edge.to.id);
        if (edge.to.id === nodeId) neighbors.add(edge.from.id);
      });
    }
    const active = nodeId || this.selected?.id;
    this.shadowRoot.querySelectorAll(".graph-node").forEach((element) => {
      const id = element.dataset.id;
      element.classList.toggle("dim", Boolean(nodeId) && !neighbors.has(id));
    });
    this.shadowRoot.querySelectorAll(".edge").forEach((element, index) => {
      const edge = graph.edges[index];
      const incident = Boolean(active) && (edge.from.id === active || edge.to.id === active);
      element.classList.toggle("dim", Boolean(nodeId) && !incident);
      element.classList.toggle("highlight", incident);
    });
  }

  _topoBind(svg) {
    const graph = this._topoGraph;
    if (!svg || !graph) return;
    svg.addEventListener("pointerdown", (event) => {
      const nodeElement = event.target.closest?.(".graph-node");
      const point = this._topoPoint(event);
      if (!point) return;
      if (nodeElement) {
        const id = nodeElement.dataset.id;
        const position = this.topo.positions.get(id);
        if (!position) return;
        this.topo.drag = { id, dx: position.x - point.x, dy: position.y - point.y, moved: false, sx: point.x, sy: point.y };
        this.topo.suppressClickId = null;
        nodeElement.setPointerCapture?.(event.pointerId);
      } else if (!event.target.closest?.(".edge")) {
        svg.setPointerCapture?.(event.pointerId);
        this.topo.pan = { sx: event.clientX, sy: event.clientY, tx: this.topo.transform.x, ty: this.topo.transform.y, moved: false };
      }
    });
    svg.addEventListener("pointermove", (event) => {
      if (this.topo.drag) {
        const point = this._topoPoint(event);
        if (!point) return;
        const drag = this.topo.drag;
        if (Math.hypot(point.x - drag.sx, point.y - drag.sy) > 0.35) drag.moved = true;
        const position = this.topo.positions.get(drag.id);
        if (position) {
          position.x = point.x + drag.dx;
          position.y = point.y + drag.dy;
          const node = graph.nodes.find((candidate) => candidate.id === drag.id);
          if (node) { node.x = position.x; node.y = position.y; }
          if (this.topo.paused) this._topoTick();
        }
        return;
      }
      if (this.topo.pan) {
        const pan = this.topo.pan;
        const matrix = svg.getScreenCTM();
        this.topo.transform.x = pan.tx + (event.clientX - pan.sx) / (matrix?.a || 1);
        this.topo.transform.y = pan.ty + (event.clientY - pan.sy) / (matrix?.d || 1);
        this._topoApplyTransform();
      }
    });
    const endPointer = (event) => {
      if (this.topo.drag) {
        if (this.topo.drag.moved) this.topo.suppressClickId = this.topo.drag.id;
        this.topo.drag = null;
      }
      this.topo.pan = null;
    };
    svg.addEventListener("pointerup", endPointer);
    svg.addEventListener("pointercancel", endPointer);
    svg.addEventListener("wheel", (event) => {
      event.preventDefault();
      const factor = event.deltaY < 0 ? 1.1 : 0.9;
      this.topo.transform.k = Math.max(0.3, Math.min(3, this.topo.transform.k * factor));
      this._topoApplyTransform();
    }, { passive: false });
    svg.querySelectorAll(".graph-node").forEach((element) => {
      element.addEventListener("mouseenter", () => this._topoHighlight(element.dataset.id));
      element.addEventListener("mouseleave", () => this._topoHighlight(null));
      element.addEventListener("focus", () => this._topoHighlight(element.dataset.id));
      element.addEventListener("blur", () => this._topoHighlight(null));
    });
  }

  edgeSvg(edge, index) {
    const midX = (edge.from.x + edge.to.x) / 2;
    const midY = (edge.from.y + edge.to.y) / 2;
    return `<g class="edge ${edge.type}" tabindex="0" role="button" data-kind="edge" data-id="${index}" aria-label="${esc(edge.from.label)} to ${esc(edge.to.label)}: ${esc(edge.label)}"><line x1="${edge.from.x}" y1="${edge.from.y}" x2="${edge.to.x}" y2="${edge.to.y}"/><g class="edge-label" transform="translate(${midX} ${midY})"><rect x="-72" y="-12" width="144" height="24" rx="12"/><text y="4">${esc(edge.label)}</text></g></g>`;
  }

  nodeSvg(node) {
    const selected = this.selected?.id === node.id;
    const state = node.status || (node.available === false ? "offline" : "unknown");
    const isRouter = node.kind === "router";
    const isBR = isRouter && node.is_border_router;
    const isLeader = isRouter && node.role === "leader";
    const icon = isRouter ? "R" : node.kind === "child" ? (node.sleepy ? "Z" : "C") : "M";
    const shape = isBR
      ? `<polygon points="0,-30 26,-10 16,24 -16,24 -26,-10"/>`
      : isRouter
        ? `<rect x="-27" y="-27" width="54" height="54" rx="12"/>`
        : node.kind === "child"
          ? `<circle r="24"/>`
          : `<rect x="-26" y="-26" width="52" height="52" rx="14"/>`;
    const badges = [
      isLeader ? `<g class="node-badge leader-badge" transform="translate(24 -24)"><circle r="10"/><text y="3.5">L</text></g>` : "",
      isBR ? `<g class="node-badge br-badge" transform="translate(-24 -24)"><circle r="10"/><text y="3.5">BR</text></g>` : "",
      node.kind === "matter" ? `<g class="node-badge matter-badge" transform="translate(24 -24)"><circle r="10"/><text y="3.5">M</text></g>` : "",
    ].join("");
    return `<g class="graph-node ${node.kind} ${esc(state)} ${selected ? "selected" : ""}" transform="translate(${node.x} ${node.y})" tabindex="0" role="button" aria-label="${esc(node.label)}, ${esc(statusLabel(state))}" data-kind="${node.kind}" data-id="${esc(node.id)}">${shape}<text class="icon" y="7">${icon}</text>${badges}<text class="label" y="52">${esc(node.label)}</text><text class="metric" y="69">${esc(node.kind === "matter" ? statusLabel(state) : node.ext_address ? node.ext_address : "")}</text></g>`;
  }

  topologyAlternative(graph) {
    return `<div class="tablewrap"><table><thead><tr><th>From</th><th>To</th><th>Evidence type</th><th>Metric</th><th>Source</th><th>Observed</th></tr></thead><tbody>${graph.edges.map((edge, index) => `<tr tabindex="0" data-kind="edge" data-id="${index}"><td>${esc(edge.from.label)}</td><td>${esc(edge.to.label)}</td><td>${esc(edge.type)}</td><td>${esc(edge.label)}</td><td>${esc(edge.source)}</td><td>${esc(display(edge.observed_at))}</td></tr>`).join("") || this.emptyRow(6)}</tbody></table></div>`;
  }

  stalePanel() {
    const stale = this.snapshot.thread?.stale_devices || [];
    if (!stale.length) return "";
    return `<section class="panel"><div class="panelhead"><div><p class="eyebrow">STALE / OFFLINE</p><h2>Not currently reporting</h2></div><span>${stale.length} device${stale.length === 1 ? "" : "s"} with offline or older evidence</span></div><div class="tablewrap"><table><thead><tr><th>Device</th><th>Role</th><th>State</th><th>Last seen</th><th>Age</th><th>Sources</th></tr></thead><tbody>${stale.map((r) => `<tr tabindex="0" data-kind="${r.child_id !== null && r.child_id !== undefined ? "child" : "router"}" data-id="${esc(r.id)}"><td>${esc(r.name || r.id)}</td><td>${this.badge(r.role || "unknown")}</td><td>${this.badge(r.status)}</td><td>${esc(display(r.last_seen_at || r.observed_at))}</td><td>${esc(display(r.age_seconds, " s"))}</td><td>${esc((r.sources || []).join(", "))}</td></tr>`).join("")}</tbody></table></div></section>`;
  }

  adminView() {
    const status = this.adminStatus;
    if (!status) return `<section class="panel"><div class="panelhead"><div><p class="eyebrow">ADMIN TOOLS</p><h2>Checking availability…</h2></div></div><p class="mapnote">Admin tools are checked against the App backend.</p></section>`;
    if (!status.enabled) return `<section class="panel"><div class="panelhead"><div><p class="eyebrow">ADMIN TOOLS</p><h2>Admin tools are off</h2></div></div><p class="mapnote">Credential viewing and commissioning are disabled. Enable the <code>admin_tools</code> option in the App configuration to use them. Dataset editing is not part of this release: credentials are view-only.</p></section>`;
    const datasetSources = this.adminDataset?.sources || [];
    const credentialFields = ["network_key", "pskc", "commissioner_credential"];
    const fieldLabels = { network_name: "Network name", channel: "Channel", pan_id: "PAN ID", ext_pan_id: "Extended PAN ID", network_key: "Network key", pskc: "PSKc", commissioner_credential: "Commissioner credential", mesh_local_prefix: "Mesh-local prefix", active_timestamp: "Active timestamp" };
    return `
      ${this.adminMessage ? `<section class="provider-alert" role="status"><span>${esc(this.adminMessage)}</span></section>` : ""}
      <section class="panel"><div class="panelhead"><div><p class="eyebrow">CREDENTIALS</p><h2>Network dataset (view only)</h2></div><button id="admin-load-dataset" class="secondary">Load credentials</button></div>
      ${datasetSources.length ? datasetSources.map((source) => `<div class="admin-source"><h3>${esc(source.source_id)} ${this.badge(source.status)}</h3>${source.dataset ? `<dl class="admin-dl">${Object.entries(source.dataset).map(([key, value]) => {
        const secret = credentialFields.includes(key);
        const revealKey = `${source.source_id}:${key}`;
        const shown = !secret || this.revealed.has(revealKey);
        return `<div><dt>${esc(fieldLabels[key] || key)}</dt><dd><code>${esc(shown ? value : "••••••••••••")}</code>${secret ? `<button class="mini" data-reveal="${esc(revealKey)}">${this.revealed.has(revealKey) ? "Hide" : "Reveal"}</button>` : ""}</dd></div>`;
      }).join("")}</dl>` : `<p class="mapnote">${esc(source.detail || "No dataset returned.")}</p>`}</div>`).join("") : `<p class="mapnote">Credentials are fetched on demand from the border router and shown only in this panel. They are never stored, exported, or logged.</p>`}
      </section>
      ${status.joiner_sources?.length ? `<section class="panel"><div class="panelhead"><div><p class="eyebrow">THREAD COMMISSIONING</p><h2>Joiners (GL-S200)</h2></div><button id="admin-load-joiners" class="secondary">Load joiners</button></div>
        ${this.adminJoiners ? `<div class="tablewrap"><table><thead><tr><th>EUI-64</th><th>PSKd</th><th>Status</th><th>Timeout</th><th></th></tr></thead><tbody>${this.adminJoiners.joiners.map((j) => `<tr><td><code>${esc(j.eui64)}</code></td><td>${esc(j.pskd || "—")}</td><td>${esc(display(j.status))}</td><td>${esc(display(j.timeout, " s"))}</td><td><button class="mini danger" data-joiner-remove="${esc(j.eui64)}">${this.armedAction === `joiner-remove:${j.eui64}` ? "Confirm remove" : "Remove"}</button></td></tr>`).join("") || this.emptyRow(5)}</tbody></table></div>` : `<p class="mapnote">Load the joiner list from the border router.</p>`}
        <div class="admin-form"><label><span>EUI-64</span><input id="joiner-eui64" placeholder="02:aa:…" value="${esc(this.adminForm.eui64)}"></label><label><span>PSKd</span><input id="joiner-pskd" type="password" autocomplete="off" value="${esc(this.adminForm.pskd)}"></label><label><span>Timeout (s)</span><input id="joiner-timeout" type="number" value="${esc(this.adminForm.timeout)}" min="60" max="86400"></label><button id="joiner-add" class="primary">${this.armedAction === "joiner-add" ? "Confirm add joiner" : "Add joiner"}</button></div>
      </section>` : ""}
      ${status.matter_commissioning ? `<section class="panel"><div class="panelhead"><div><p class="eyebrow">MATTER COMMISSIONING</p><h2>Matter Server</h2></div></div>
        <div class="admin-form"><label><span>Node ID</span><input id="matter-node-id" type="number" min="1" value="${esc(this.adminForm.nodeId)}"></label><button id="matter-open-window" class="secondary">${this.armedAction === "matter-open" ? "Confirm open window" : "Open commissioning window"}</button></div>
        <div class="admin-form"><label><span>Setup code</span><input id="matter-code" inputmode="numeric" autocomplete="off" placeholder="MT:… or 11-digit code" value="${esc(this.adminForm.code)}"></label><button id="matter-commission" class="primary">${this.armedAction === "matter-commission" ? "Confirm commission" : "Commission with code"}</button></div>
      </section>` : ""}`;
  }

  historyView() {
    const incidents = [...(this.history.incidents || [])].reverse();
    return `<section class="panel"><div class="panelhead"><div><p class="eyebrow">OBSERVED CHANGES</p><h2>Incident timeline</h2></div><span>${this.history.snapshots?.length || 0} retained snapshots · bounded local history</span></div>
      <div class="timeline">${incidents.map((incident) => `<article class="incident ${esc(incident.severity)}"><div class="timeline-mark"></div><div><div class="incident-head"><strong>${esc(incident.summary)}</strong>${this.badge(incident.confidence)}</div><p>${esc(incident.before)} → ${esc(incident.after)}</p><small>${esc(incident.observed_at)} · ${esc(incident.source_id)} · ${esc(incident.kind)}</small></div></article>`).join("") || `<div class="empty-state"><strong>No observed changes yet.</strong><p>${this.snapshot.fixture_mode === false ? "Refresh evidence after a real state change; gaps and source failures remain separate from device health." : "Use “Refresh fixture” to advance to the parent-change and separate Matter-failure snapshot."}</p></div>`}</div>
      <div class="explain"><strong>Failure-layer rule</strong><p>A Thread parent change and a Matter availability failure are separate incidents unless evidence proves a relationship. A controller failure is not proof of a Thread link failure.</p></div>
    </section>`;
  }

  inspector() {
    const record = this.selectedRecord();
    if (!record) return `<aside class="inspector empty-inspector" tabindex="-1"><p class="eyebrow">INSPECTOR</p><h2>Select a record</h2><p>Choose a source, table row, or map node. You’ll get the observer, direction, timestamp, available metrics, confidence and next useful check.</p></aside>`;
    const fields = Object.entries(record).filter(([key]) => !["_kind", "clusters", "attribute_errors"].includes(key));
    let next = "Compare this observation with the prior snapshot and verify the reporting source is current.";
    if (record._kind === "child" && record.sleepy) next = "Check child age against its timeout and poll period before declaring it offline.";
    if (record._kind === "child" && record.link_quality_in != null && record.link_quality_in <= 1) next = "Compare the child’s reported inbound quality with its parent’s neighbor evidence; one direction is not the whole link.";
    if (record._kind === "matter" && record.available === false) next = record.transport === "thread" ? "Confirm Thread path and border routing before re-interviewing Matter." : `This is Matter over ${record.transport}; inspect controller reachability without blaming Thread.`;
    if (record._kind === "source" && record.status !== "ok") next = "Restore source visibility first. Device rows may be last-known rather than confirmed unhealthy.";
    return `<aside class="inspector has-record" tabindex="-1"><button id="inspector-close" class="inspector-close" aria-label="Close inspector and return to the selected record">← Back</button><p class="eyebrow">${esc(record._kind.toUpperCase())} INSPECTOR</p><h2>${esc(record.label || record.ha_name || record.id)}</h2><div class="inspector-state">${this.badge(record.status || "unknown")}<span>Observed ${esc(display(record.observed_at))}</span></div><dl>${fields.map(([key, value]) => `<div><dt>${esc(key.replaceAll("_", " "))}</dt><dd>${esc(Array.isArray(value) ? value.join(", ") : value && typeof value === "object" ? JSON.stringify(value) : display(value))}</dd></div>`).join("")}</dl><div class="next-check"><strong>Next useful check</strong><p>${esc(next)}</p></div></aside>`;
  }

  bindEvents() {
    this.shadowRoot.querySelectorAll("[data-tab]").forEach((button) => button.addEventListener("click", () => { this.tab = button.dataset.tab; this.render(); }));
    this.shadowRoot.getElementById("search")?.addEventListener("input", (event) => { this.query = event.target.value; this.render(); });
    this.shadowRoot.getElementById("source-filter")?.addEventListener("change", (event) => { this.sourceFilter = event.target.value; this.render(); });
    this.shadowRoot.getElementById("status-filter")?.addEventListener("change", (event) => { this.statusFilter = event.target.value; this.render(); });
    this.shadowRoot.getElementById("refresh")?.addEventListener("click", () => this.refreshEvidence());
    this.shadowRoot.getElementById("export")?.addEventListener("click", () => this.exportData());
    this.shadowRoot.getElementById("inspector-close")?.addEventListener("click", () => this.closeInspector());
    this.shadowRoot.getElementById("zoom-in")?.addEventListener("click", () => { this.topo.transform.k = Math.min(3, this.topo.transform.k * 1.2); this._topoApplyTransform(); });
    this.shadowRoot.getElementById("zoom-out")?.addEventListener("click", () => { this.topo.transform.k = Math.max(0.3, this.topo.transform.k / 1.2); this._topoApplyTransform(); });
    this.shadowRoot.getElementById("zoom-reset")?.addEventListener("click", () => { this._topoRefit(); });
    this.shadowRoot.getElementById("topo-pause")?.addEventListener("click", () => {
      this.topo.paused = !this.topo.paused;
      const button = this.shadowRoot.getElementById("topo-pause");
      if (button) { button.textContent = this.topo.paused ? "Resume layout" : "Pause layout"; button.setAttribute("aria-pressed", String(this.topo.paused)); button.dataset.paused = String(this.topo.paused); }
      const svg = this.shadowRoot.getElementById("topology-map");
      if (svg) svg.dataset.paused = String(this.topo.paused);
      if (!this.topo.paused) this._topoStart();
    });
    this.shadowRoot.getElementById("topo-search")?.addEventListener("input", (event) => {
      this.topo.search = event.target.value;
      const query = this.topo.search.trim().toLowerCase();
      const graph = this._topoGraph;
      this.shadowRoot.querySelectorAll(".graph-node").forEach((element) => element.classList.remove("found"));
      if (!query || !graph) return;
      const match = graph.nodes.find((node) => node.label.toLowerCase().includes(query) || node.id.toLowerCase().includes(query) || String(node.ext_address || "").toLowerCase().includes(query));
      if (match) {
        const element = this.shadowRoot.querySelector(`.graph-node[data-id="${CSS.escape(match.id)}"]`);
        if (element) element.classList.add("found");
        const position = this.topo.positions.get(match.id);
        if (position) {
          this.topo.transform.x = 560 - position.x * this.topo.transform.k;
          this.topo.transform.y = 325 - position.y * this.topo.transform.k;
          this._topoApplyTransform();
        }
      }
    });
    const topoSvg = this.shadowRoot.getElementById("topology-map");
    if (topoSvg && this.tab === "topology") {
      this._topoBind(topoSvg);
      this._topoHighlight(null);
      this._topoStart();
    }
    this.shadowRoot.getElementById("admin-load-dataset")?.addEventListener("click", () => this.loadDataset());
    this.shadowRoot.getElementById("admin-load-joiners")?.addEventListener("click", () => this.loadJoiners());
    this.shadowRoot.querySelectorAll("[data-reveal]").forEach((button) => button.addEventListener("click", () => {
      const key = button.dataset.reveal;
      if (this.revealed.has(key)) this.revealed.delete(key); else this.revealed.add(key);
      this.render();
    }));
    this.shadowRoot.querySelectorAll("[data-joiner-remove]").forEach((button) => button.addEventListener("click", () => {
      const eui64 = button.dataset.joinerRemove;
      this.adminAction(`joiner-remove:${eui64}`, { action: "remove", source_id: "gl-s200", eui64 });
    }));
    const formBindings = [["joiner-eui64", "eui64"], ["joiner-pskd", "pskd"], ["joiner-timeout", "timeout"], ["matter-node-id", "nodeId"], ["matter-code", "code"]];
    formBindings.forEach(([id, key]) => {
      this.shadowRoot.getElementById(id)?.addEventListener("input", (event) => { this.adminForm[key] = event.target.value; });
    });
    this.shadowRoot.getElementById("joiner-add")?.addEventListener("click", () => {
      this.adminAction("joiner-add", { action: "add", source_id: "gl-s200", eui64: this.adminForm.eui64, pskd: this.adminForm.pskd, timeout: Number(this.adminForm.timeout || 3600) });
    });
    this.shadowRoot.getElementById("matter-open-window")?.addEventListener("click", () => {
      this.adminAction("matter-open", { action: "open_window", node_id: Number(this.adminForm.nodeId || 0), timeout: 300 });
    });
    this.shadowRoot.getElementById("matter-commission")?.addEventListener("click", () => {
      this.adminAction("matter-commission", { action: "commission_with_code", code: this.adminForm.code });
    });
    this.shadowRoot.querySelectorAll("[data-sort-table]").forEach((button) => button.addEventListener("click", () => this.setSort(button.dataset.sortTable, button.dataset.sortKey)));
    this.shadowRoot.querySelectorAll("[data-kind][data-id]").forEach((row) => {
      const choose = () => this.select(row.dataset.kind, row.dataset.id);
      row.addEventListener("click", () => {
        if (this.topo.suppressClickId === row.dataset.id) { this.topo.suppressClickId = null; return; }
        choose();
      });
      row.addEventListener("keydown", (event) => { if (["Enter", " "].includes(event.key)) { event.preventDefault(); choose(); } });
    });
  }

  styles() {
    return `
      :host { --ink:#e8edf7; --muted:#98a6bd; --panel:#111a2a; --panel2:#162237; --line:#2b3951; --cyan:#4fd1c5; --blue:#65a7ff; --amber:#f8c15c; --red:#ff6f7f; --green:#66d19e; --violet:#b59cff; display:block; min-height:100%; background:#08111f; color:var(--ink); font-family:Inter,ui-sans-serif,system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
      * { box-sizing:border-box; }
      button,input,select { font:inherit; }
      button { color:inherit; }
      button:focus-visible,input:focus-visible,select:focus-visible,[tabindex]:focus-visible,summary:focus-visible { outline:3px solid #fff; outline-offset:3px; }
      main { min-height:100vh; min-height:100dvh; padding:28px; background:radial-gradient(circle at 90% -10%,#193b56 0,transparent 34%),radial-gradient(circle at 5% 25%,#142d48 0,transparent 24%),#08111f; }
      .visually-hidden { position:absolute!important; width:1px; height:1px; margin:-1px; padding:0; overflow:hidden; clip:rect(0 0 0 0); white-space:nowrap; border:0; }
      .export-error { max-width:1600px; margin:14px auto 0; border:1px solid #8f3b4a; background:#3a1820; color:#fecdd3; border-radius:12px; padding:11px 14px; font-size:.8rem; }
      .inspector-close { display:inline-flex; align-items:center; gap:6px; margin-bottom:10px; padding:6px 10px; font-size:.75rem; font-weight:700; }
      h1,h2,p { margin:0; } h1 { font-size:clamp(1.65rem,3vw,2.45rem); letter-spacing:-.04em; } h2 { font-size:1.1rem; } small,.subtitle { color:var(--muted); }
      .eyebrow { color:var(--cyan); font-size:.68rem; font-weight:800; letter-spacing:.14em; margin-bottom:6px; }
      .topbar { display:flex; justify-content:space-between; gap:20px; align-items:flex-end; max-width:1600px; margin:auto; }
      .subtitle { margin-top:8px; }
      .actions,.zoom { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
      button { border:1px solid var(--line); background:#17243a; border-radius:10px; padding:9px 13px; cursor:pointer; }
      button:hover { border-color:var(--cyan); background:#1d304b; }
      button.primary { color:#06131d; background:var(--cyan); border-color:var(--cyan); font-weight:800; }
      .tabs { display:flex; gap:6px; max-width:1600px; margin:28px auto 0; border-bottom:1px solid var(--line); }
      .tab { border:0; background:transparent; border-radius:10px 10px 0 0; color:var(--muted); padding:12px 18px; }
      .tab.active { color:#fff; background:var(--panel); box-shadow:inset 0 -3px var(--cyan); }
      .filterbar { max-width:1600px; margin:14px auto; display:grid; grid-template-columns:minmax(260px,1fr) 200px 200px auto; gap:10px; align-items:end; }
      .provider-alert { max-width:1600px; margin:14px auto 0; display:flex; gap:10px; flex-wrap:wrap; border:1px solid #8c672a; background:#392a13; color:#fde3a7; border-radius:12px; padding:11px 14px; font-size:.78rem; }
      .filterbar label,.timestamp { display:flex; flex-direction:column; gap:5px; color:var(--muted); font-size:.75rem; }
      input,select { width:100%; color:var(--ink); background:#0d1727; border:1px solid var(--line); border-radius:9px; padding:10px 12px; }
      .timestamp { align-items:flex-end; padding:7px 0; } .timestamp strong { color:var(--ink); font-size:.75rem; }
      .layout { max-width:1600px; margin:auto; display:grid; grid-template-columns:minmax(0,1fr) 330px; gap:14px; align-items:start; }
      .workspace { min-width:0; }
      .cards { display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin-bottom:10px; }
      .card,.panel,.inspector,.sources { background:linear-gradient(145deg,rgba(20,32,52,.96),rgba(13,23,39,.96)); border:1px solid var(--line); box-shadow:0 18px 50px rgba(0,0,0,.2); }
      .card { border-radius:14px; padding:16px; display:flex; flex-direction:column; gap:5px; } .card span { color:var(--muted); font-size:.75rem; } .card strong { font-size:1.9rem; } .card small { font-size:.75rem; }
      .sources { display:flex; gap:8px; padding:8px; border-radius:14px; margin-bottom:10px; }
      .source { flex:1; display:flex; align-items:center; text-align:left; gap:10px; background:#0e192a; } .source span:last-child { display:flex; flex-direction:column; gap:3px; }
      .state { width:12px; height:12px; flex:0 0 auto; border-radius:50%; background:var(--muted); box-shadow:0 0 0 4px rgba(152,166,189,.12); } .state.ok { background:var(--green); box-shadow:0 0 0 4px rgba(102,209,158,.12); } .state.offline,.state.access_denied,.state.timeout { background:var(--red); } .state.partial,.state.stale,.state.not_enabled { background:var(--amber); }
      .panel { border-radius:14px; margin-bottom:10px; overflow:hidden; }
      .panelhead { display:flex; justify-content:space-between; gap:12px; align-items:center; padding:14px 16px; border-bottom:1px solid var(--line); } .panelhead > span { color:var(--muted); font-size:.72rem; text-align:right; }
      .tablewrap { width:100%; overflow:auto; }
      table { width:100%; border-collapse:collapse; font-size:.75rem; white-space:nowrap; }
      th { color:#b9c8dc; background:#0d1727; text-align:left; font-size:.67rem; text-transform:uppercase; letter-spacing:.06em; }
      th,td { padding:10px 12px; border-bottom:1px solid rgba(43,57,81,.7); }
      th button { padding:0; border:0; background:transparent; text-transform:inherit; letter-spacing:inherit; font-size:inherit; }
      tbody tr[tabindex] { cursor:pointer; } tbody tr[tabindex]:hover { background:#1b2b43; }
      code { color:#9fd7ff; } .empty { text-align:center; color:var(--muted); padding:24px; }
      .badge { display:inline-flex; align-items:center; border:1px solid #465875; background:#1d2a3f; border-radius:99px; padding:3px 7px; font-size:.65rem; font-weight:700; text-transform:none; }
      .badge.ok,.badge.matched,.badge.leader { color:#a7f3d0; border-color:#2d7659; background:#133429; } .badge.offline,.badge.error { color:#fecdd3; border-color:#8f3b4a; background:#3a1820; } .badge.ambiguous,.badge.partial,.badge.warning { color:#fde3a7; border-color:#8c672a; background:#392a13; } .badge.thread_only,.badge.unmapped,.badge.unknown { color:#cbd5e1; }
      .inspector { position:sticky; top:14px; max-height:calc(100vh - 28px); overflow:auto; border-radius:14px; padding:18px; }
      .inspector h2 { font-size:1.25rem; overflow-wrap:anywhere; } .inspector-state { display:flex; align-items:center; justify-content:space-between; gap:10px; margin:12px 0; color:var(--muted); font-size:.7rem; }
      dl { margin:0; } dl div { display:grid; grid-template-columns:42% 1fr; gap:10px; padding:8px 0; border-bottom:1px solid var(--line); } dt { color:var(--muted); font-size:.68rem; text-transform:uppercase; } dd { margin:0; font-size:.75rem; overflow-wrap:anywhere; }
      .next-check,.explain { margin-top:14px; border-left:3px solid var(--cyan); background:#0d1e2e; padding:12px; border-radius:0 10px 10px 0; } .next-check p,.explain p { color:#c4d0e1; margin-top:6px; font-size:.78rem; line-height:1.5; }
      .empty-inspector { color:var(--muted); } .empty-inspector h2 { color:var(--ink); margin-bottom:8px; }
      .topology-panel { min-height:720px; }
      .legend { display:flex; gap:18px; flex-wrap:wrap; padding:10px 16px; color:var(--muted); font-size:.7rem; } .legend span { display:flex; align-items:center; gap:7px; }
      .line { width:26px; height:3px; background:var(--green); } .line.unknown { background:repeating-linear-gradient(90deg,#9cacc2 0 4px,transparent 4px 9px); } .line.weak { background:var(--amber); } .line.inferred { background:repeating-linear-gradient(90deg,var(--violet) 0 5px,transparent 5px 9px); }
      .nodekey { width:13px; height:13px; border-radius:50%; background:var(--blue); } .nodekey.child { background:var(--cyan); } .nodekey.matter { background:var(--violet); border-radius:4px; }
      .mapwrap { overflow:auto; background:radial-gradient(circle at center,#132843 0,#091322 68%); }
      svg { display:block; min-width:0; width:100%; height:auto; aspect-ratio:1120/650; }
      .edge line { stroke:#9cacc2; stroke-width:3; } .edge.unknown line { stroke-dasharray:4 6; } .edge.none line { stroke:#ff8095; } .edge.medium line { stroke:var(--blue); } .edge:focus line { stroke-width:7; } .edge.strong line { stroke:var(--green); } .edge.weak line { stroke:var(--amber); } .edge.inferred line { stroke:var(--violet); stroke-dasharray:8 8; } .edge.bridge line { stroke:var(--blue); stroke-dasharray:3 6; }
      .edge rect { fill:#0c1727; stroke:#31435f; } .edge text { fill:#c4d0e1; text-anchor:middle; font-size:10px; }
      .graph-node { cursor:pointer; } .graph-node circle { fill:#182942; stroke-width:3; stroke:var(--blue); } .graph-node.child circle { stroke:var(--cyan); } .graph-node.matter circle { stroke:var(--violet); } .graph-node.offline circle { stroke:var(--red); } .graph-node.selected circle { stroke:#fff; stroke-width:5; filter:url(#glow); }
      .graph-node .icon { fill:#fff; text-anchor:middle; font-size:19px; font-weight:900; } .graph-node .label { fill:#f3f6fb; text-anchor:middle; font-size:11px; font-weight:700; } .graph-node .metric { fill:#93a5bf; text-anchor:middle; font-size:9px; }
      .mapnote { color:var(--muted); padding:12px 16px; font-size:.72rem; line-height:1.5; }
      .topo-tools { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
      .topo-search input { min-width:170px; }
      #topology-map { touch-action:none; }
      #topology-map:active { cursor:grabbing; }
      .edge .edge-label { opacity:0; transition:opacity .15s; pointer-events:none; }
      .edge.highlight .edge-label { opacity:1; }
      .edge.highlight line { stroke-width:5; }
      .edge.dim { opacity:.12; }
      .graph-node { transition:opacity .15s; }
      .graph-node.dim { opacity:.22; }
      .graph-node.found circle,.graph-node.found rect,.graph-node.found polygon { stroke:#fff; stroke-width:5; filter:url(#glow); }
      .graph-node polygon { fill:#182942; stroke-width:3; stroke:var(--blue); }
      .graph-node rect { fill:#182942; stroke-width:3; stroke:var(--blue); }
      .graph-node.child rect { stroke:var(--cyan); }
      .graph-node.matter rect { stroke:var(--violet); }
      .node-badge circle { fill:#0c1727; stroke-width:2; }
      .node-badge text { fill:#fff; text-anchor:middle; font-size:8px; font-weight:900; }
      .node-badge.leader-badge circle { stroke:var(--amber); fill:#3a2c10; }
      .node-badge.br-badge circle { stroke:var(--cyan); }
      .node-badge.matter-badge circle { stroke:var(--violet); }
      .admin-source { padding:12px 16px; border-top:1px solid var(--line); }
      .admin-source h3 { margin:0 0 8px; font-size:.85rem; display:flex; gap:8px; align-items:center; }
      .admin-dl div { display:grid; grid-template-columns:200px 1fr; gap:10px; padding:6px 0; border-bottom:1px solid rgba(43,57,81,.5); }
      .admin-dl dt { color:var(--muted); font-size:.7rem; text-transform:uppercase; }
      .admin-dl dd { margin:0; font-size:.78rem; display:flex; gap:8px; align-items:center; overflow-wrap:anywhere; }
      .admin-form { display:flex; gap:10px; flex-wrap:wrap; align-items:end; padding:12px 16px; border-top:1px solid var(--line); }
      .admin-form label { display:flex; flex-direction:column; gap:5px; color:var(--muted); font-size:.72rem; flex:1 1 150px; }
      button.mini { padding:3px 8px; font-size:.65rem; border-radius:7px; }
      button.mini.danger { border-color:#8f3b4a; color:#fecdd3; }
      .table-alternative { border-top:1px solid var(--line); } summary { cursor:pointer; padding:12px 16px; color:#cbd7e8; font-size:.78rem; }
      .timeline { padding:18px; } .incident { display:grid; grid-template-columns:18px 1fr; gap:10px; position:relative; padding-bottom:22px; } .incident:before { content:""; position:absolute; left:6px; top:14px; bottom:0; width:2px; background:var(--line); } .incident:last-child:before { display:none; } .timeline-mark { width:14px; height:14px; border-radius:50%; background:var(--amber); z-index:1; } .incident.error .timeline-mark { background:var(--red); } .incident-head { display:flex; gap:10px; align-items:center; } .incident p { color:#c7d2e3; margin:6px 0; } .incident small { font-size:.68rem; }
      .empty-state { padding:22px; text-align:center; color:var(--muted); } .empty-state strong { color:var(--ink); } .empty-state p { margin-top:8px; }
      .explain { margin:0 18px 18px; }
      .loading,.error { max-width:600px; margin:15vh auto; padding:24px; background:var(--panel); border:1px solid var(--line); border-radius:14px; text-align:center; }
      @media (max-width:1000px) { main { padding:16px; } .layout { grid-template-columns:1fr; } .inspector { position:static; max-height:none; } .cards { grid-template-columns:repeat(2,1fr); } .filterbar { grid-template-columns:1fr 1fr; } .search { grid-column:1/-1; } .timestamp { align-items:flex-start; } }
      @media (max-width:620px) { main { padding:10px; } .topbar { align-items:flex-start; flex-direction:column; } .actions { width:100%; } .actions button { flex:1 1 140px; } .tabs { overflow:auto; } .filterbar { grid-template-columns:1fr; } .search { grid-column:auto; } .cards { grid-template-columns:1fr 1fr; } .card strong { font-size:1.45rem; } .sources { flex-direction:column; } .panelhead { align-items:flex-start; flex-direction:column; } .panelhead > span { text-align:left; } .legend { gap:10px; } .empty-inspector { display:none; } .inspector.has-record { position:fixed; left:8px; right:8px; bottom:8px; top:auto; max-height:58dvh; z-index:30; overflow:auto; box-shadow:0 24px 60px rgba(0,0,0,.55); } }
      @media (prefers-reduced-motion:reduce) { *,*::before,*::after { scroll-behavior:auto!important; transition:none!important; animation:none!important; } }
    `;
  }
}

customElements.define("meshcop-console-panel", MeshCoPConsolePanel);
