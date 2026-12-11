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
  ok: "Healthy evidence",
  matched: "Verified match",
  ambiguous: "Ambiguous",
  unmapped: "Unmapped",
  thread_only: "Thread only",
  offline: "Offline source",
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
  }

  disconnectedCallback() {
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
    const response = await fetch(route[0], { method: route[1], headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error(`Workbench backend returned HTTP ${response.status}`);
    const contentType = response.headers.get("content-type") || "";
    if (!contentType.includes("application/json")) throw new Error("Workbench backend returned an unexpected response");
    return response.json();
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
    } catch (error) {
      this.snapshot = { error: String(error) };
      this.render();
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
    const entryId = this._config.entry_id;
    const button = this.shadowRoot.getElementById("refresh");
    if (button) { button.disabled = true; button.textContent = "Refreshing…"; }
    try {
      this.snapshot = await this._call("meshcop_console/refresh", { entry_id: entryId });
      this.history = await this._call("meshcop_console/history", { entry_id: entryId });
      this._statusMessage = this._summarize("Refreshed to");
      this.render();
      // The button disables itself while the reload runs, which drops
      // focus before render-preservation can capture it; return focus
      // to the control that started the refresh explicitly.
      queueMicrotask(() => this.shadowRoot.getElementById("refresh")?.focus({ preventScroll: true }));
    } catch (error) {
      this.snapshot = { error: String(error) };
      this.render();
      queueMicrotask(() => this.shadowRoot.getElementById("refresh")?.focus({ preventScroll: true }));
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
    this.selected = { kind, id };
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
      ...(this.snapshot.matter?.nodes || []).map((row) => ({ ...row, _kind: "matter" })),
    ];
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
            <p class="eyebrow">${fixtureMode ? "PRIVATE FIXTURE MODE" : "LIVE READ-ONLY MODE"} · CUSTOM UI</p>
            <h1>MeshCoP Console</h1>
            <p class="subtitle">${esc(network.name)} · Partition ${esc(display(network.partition_id))} · Channel ${esc(display(network.channel))}</p>
          </div>
          <div class="actions">
            <button id="refresh" class="secondary" title="${fixtureMode ? "Advance to the next sanitized fixture snapshot" : "Reload admitted cached and local-read evidence"}">${fixtureMode ? "Refresh fixture" : "Refresh evidence"}</button>
            <button id="export" class="primary">Export redacted</button>
          </div>
        </header>
        <div id="live-status" class="visually-hidden" role="status" aria-live="polite">${esc(this._statusMessage)}</div>
        ${this._exportError ? `<div class="export-error" role="alert">${esc(this._exportError)}</div>` : ""}
        <nav class="tabs" aria-label="Workbench views">
          ${this.tabButton("inventory", "Inventory")}
          ${this.tabButton("topology", "Topology")}
          ${this.tabButton("history", "History")}
        </nav>
        ${alerts.length ? `<section class="provider-alert" role="status"><strong>${alerts.length} evidence source${alerts.length === 1 ? "" : "s"} need attention.</strong><span>Device state is not inferred from a provider outage. Inspect the source cards below.</span></section>` : ""}
        ${this.filters()}
        <div class="layout">
          <section class="workspace">
            ${this.tab === "inventory" ? this.inventory() : ""}
            ${this.tab === "topology" ? this.topology() : ""}
            ${this.tab === "history" ? this.historyView() : ""}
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
    const warnings = [...routers, ...children].filter((r) => ["stale", "partial", "offline", "last_known"].includes(r.status)).length;
    const unavailable = matter.filter((r) => r.available === false).length;
    return `
      <section class="cards" aria-label="Snapshot summary">
        ${this.card("Routers", routers.length, "Actual provider records")}
        ${this.card("Children", children.length, `${children.filter((r) => r.sleepy === true).length} confirmed sleepy`)}
        ${this.card("Matter endpoints", matter.length, `${unavailable} unavailable`)}
        ${this.card("Verified joins", correlations.filter((r) => r.status === "matched").length, `${warnings} stale/partial Thread rows`)}
      </section>
      ${this.sourceStrip()}
      <section class="panel"><div class="panelhead"><div><p class="eyebrow">THREAD</p><h2>Router table</h2></div><span>${this.rows("routers").length} records</span></div>${this.routerTable()}</section>
      <section class="panel"><div class="panelhead"><div><p class="eyebrow">THREAD</p><h2>Child table</h2></div><span>Sleepy devices are not judged by quick reachability</span></div>${this.childTable()}</section>
      <section class="panel"><div class="panelhead"><div><p class="eyebrow">MATTER SERVER EVIDENCE</p><h2>Matter endpoints</h2></div><span>Fabric preserved; no second controller</span></div>${this.matterTable()}</section>
      <section class="panel"><div class="panelhead"><div><p class="eyebrow">CROSS-LAYER</p><h2>Identity decisions</h2></div><span>Names, IPs, RSSI and RLOC16 never confirm identity</span></div>${this.correlationTable()}</section>`;
  }

  card(label, value, detail) {
    return `<article class="card"><span>${esc(label)}</span><strong>${esc(value)}</strong><small>${esc(detail)}</small></article>`;
  }

  sourceStrip() {
    return `<section class="sources" aria-label="Evidence sources">${this.rows("sources").map((source) => `<button class="source" data-kind="source" data-id="${esc(source.id)}"><span class="state ${esc(source.status)}" aria-hidden="true"></span><span><strong>${esc(source.provider)}</strong><small>${esc(statusLabel(source.status))} · ${esc(source.source_method || "method unknown")} · ${esc(source.effect_class || "effect unknown")}</small><small>${esc(source.observed_at)}</small></span></button>`).join("")}</section>`;
  }

  header(table, key, label) {
    const active = this.sort.table === table && this.sort.key === key;
    const order = active ? (this.sort.direction === 1 ? "ascending" : "descending") : "none";
    return `<th aria-sort="${order}"><button data-sort-table="${table}" data-sort-key="${key}">${esc(label)}${active ? (this.sort.direction === 1 ? " ↑" : " ↓") : ""}</button></th>`;
  }

  routerTable() {
    const rows = this.rows("routers");
    return `<div class="tablewrap"><table><thead><tr>${this.header("routers", "router_id", "Router ID")}<th>RLOC16</th>${this.header("routers", "role", "Role")}<th>Next hop</th><th>Path cost</th><th>LQI in / out</th><th>RSSI mean / last</th><th>Margin</th><th>Age</th><th>Source time</th></tr></thead><tbody>${rows.map((r) => `<tr tabindex="0" data-kind="router" data-id="${esc(r.id)}"><td>${esc(display(r.router_id))}</td><td><code>${esc(display(r.rloc16))}</code></td><td>${this.badge(r.role)}</td><td>${esc(display(r.next_hop))}</td><td>${esc(display(r.path_cost))}</td><td>${esc(display(r.link_quality_in))} / ${esc(display(r.link_quality_out))}</td><td>${esc(display(r.rssi_mean, " dBm"))} / ${esc(display(r.rssi_last, " dBm"))}</td><td>${esc(display(r.link_margin, " dB"))}</td><td>${esc(display(r.age, " s"))}</td><td>${esc(r.observed_at)}</td></tr>`).join("") || this.emptyRow(10)}</tbody></table></div>`;
  }

  childTable() {
    const rows = this.rows("children");
    return `<div class="tablewrap"><table><thead><tr>${this.header("children", "child_id", "Child ID")}<th>RLOC16</th><th>Parent</th><th>Mode</th><th>Sleepy</th><th>Timeout / poll</th><th>LQI</th><th>RSSI mean / last</th><th>Margin</th><th>Age</th><th>State</th></tr></thead><tbody>${rows.map((r) => `<tr tabindex="0" data-kind="child" data-id="${esc(r.id)}"><td>${esc(display(r.child_id))}</td><td><code>${esc(display(r.rloc16))}</code></td><td>${esc(display(r.parent_id))}</td><td>${esc(display(r.mode))}</td><td>${r.sleepy === true ? "Yes" : r.sleepy === false ? "No" : "Unknown"}</td><td>${esc(display(r.timeout, " s"))} / ${esc(display(r.poll_period, " ms"))}</td><td>${esc(display(r.link_quality_in))}</td><td>${esc(display(r.rssi_mean, " dBm"))} / ${esc(display(r.rssi_last, " dBm"))}</td><td>${esc(display(r.link_margin, " dB"))}</td><td>${esc(display(r.age, " s"))}</td><td>${this.badge(r.status)}</td></tr>`).join("") || this.emptyRow(11)}</tbody></table></div>`;
  }

  matterTable() {
    const rows = this.rows("matter");
    return `<div class="tablewrap"><table><thead><tr>${this.header("matter", "node_id", "Node")}<th>Endpoint</th><th>Name</th><th>Transport</th><th>Device type</th><th>Available</th><th>Commissioning</th><th>Software</th><th>Last event</th><th>Errors</th></tr></thead><tbody>${rows.map((r) => `<tr tabindex="0" data-kind="matter" data-id="${esc(r.id)}"><td>${esc(r.node_id)}</td><td>${esc(r.endpoint)}</td><td>${esc(r.ha_name)}</td><td>${this.badge(r.transport)}</td><td>${esc(r.device_type)}</td><td>${this.badge(r.status)}</td><td>${esc(r.commissioning_state)}</td><td>${esc(display(r.software_version))}</td><td>${esc(display(r.last_event))}</td><td>${esc(r.attribute_errors?.join(", ") || "None")}</td></tr>`).join("") || this.emptyRow(10)}</tbody></table></div>`;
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
    const width = 1120;
    const height = 650;
    const viewWidth = width / this.zoom;
    const viewHeight = height / this.zoom;
    const viewX = (width - viewWidth) / 2;
    const viewY = (height - viewHeight) / 2;
    return `<section class="panel topology-panel">
      <div class="panelhead"><div><p class="eyebrow">CUSTOM TOPOLOGY</p><h2>Evidence map</h2></div><div class="zoom" aria-label="Map zoom"><button id="zoom-out" aria-label="Zoom out">−</button><output>${Math.round(this.zoom * 100)}%</output><button id="zoom-in" aria-label="Zoom in">+</button><button id="zoom-reset">Reset</button></div></div>
      <div class="legend"><span><i class="line strong"></i>Observed good</span><span><i class="line weak"></i>Observed weak</span><span><i class="line inferred"></i>Cross-layer association</span><span><i class="nodekey router"></i>Router</span><span><i class="nodekey child"></i>Child</span><span><i class="nodekey matter"></i>Matter endpoint</span></div>
      <div class="mapwrap">
        <svg id="topology-map" viewBox="${viewX} ${viewY} ${viewWidth} ${viewHeight}" role="img" aria-labelledby="map-title map-desc">
          <title id="map-title">Thread and Matter evidence topology</title>
          <desc id="map-desc">Custom interactive map. Every node and relationship is also available in the synchronized tables.</desc>
          <defs><filter id="glow"><feGaussianBlur stdDeviation="5" result="blur"/><feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>
          <g class="zones"><rect x="20" y="30" width="1080" height="360" rx="24"/><text x="48" y="66">THREAD MESH · observed provider evidence</text><rect x="20" y="420" width="1080" height="200" rx="24"/><text x="48" y="456">MATTER LAYER · controller evidence</text></g>
          <g class="edges">${graph.edges.map((edge) => this.edgeSvg(edge)).join("")}</g>
          <g class="nodes">${graph.nodes.map((node) => this.nodeSvg(node)).join("")}</g>
        </svg>
      </div>
      <p class="mapnote">Edges show only reported parent relationships or explicit scoped identity evidence. No guessed mesh links. Select a node for source, direction, timestamps and the next useful check.</p>
      <details class="table-alternative"><summary>Open topology table alternative</summary>${this.topologyAlternative(graph)}</details>
    </section>`;
  }

  graphModel() {
    const routers = this.snapshot.thread?.routers || [];
    const children = this.snapshot.thread?.children || [];
    const routes = this.snapshot.thread?.routes || [];
    const matter = this.snapshot.matter?.nodes || [];
    const correlations = this.snapshot.correlations || [];
    const nodes = [];
    const positions = new Map();
    routers.forEach((row, index) => {
      const x = 150 + (index * 820) / Math.max(1, routers.length - 1);
      const node = { ...row, kind: "router", x, y: 125, label: `${row.role} · R${row.router_id}` };
      nodes.push(node); positions.set(row.id, node);
    });
    const childrenByParent = new Map();
    children.forEach((row) => {
      const list = childrenByParent.get(row.parent_id) || [];
      list.push(row); childrenByParent.set(row.parent_id, list);
    });
    children.forEach((row) => {
      const parent = positions.get(row.parent_id);
      const siblings = childrenByParent.get(row.parent_id) || [row];
      const index = siblings.indexOf(row);
      const x = parent ? parent.x + (index - (siblings.length - 1) / 2) * 135 : 540;
      const node = { ...row, kind: "child", x: Math.max(90, Math.min(1030, x)), y: 305, label: `Child ${row.child_id}${row.sleepy ? " · sleepy" : ""}` };
      nodes.push(node); positions.set(row.id, node);
    });
    matter.forEach((row, index) => {
      const x = 90 + (index * 940) / Math.max(1, matter.length - 1);
      const node = { ...row, kind: "matter", x, y: 530, label: `${row.ha_name} · EP${row.endpoint}` };
      nodes.push(node); positions.set(row.id, node);
    });
    const edges = [];
    children.forEach((row) => {
      if (positions.has(row.parent_id)) edges.push({ from: positions.get(row.parent_id), to: positions.get(row.id), type: row.link_quality_in <= 1 ? "weak" : "strong", label: `LQI ${display(row.link_quality_in)} · ${display(row.rssi_last, " dBm")}`, source: row.source_id, observed_at: row.observed_at });
    });
    routes.forEach((row) => {
      if (!positions.has(row.from_id) || !positions.has(row.to_id)) return;
      edges.push({ from: positions.get(row.from_id), to: positions.get(row.to_id), type: row.link_quality_in <= 1 ? "weak" : "strong", label: `LQI ${display(row.link_quality_in)} · ${display(row.rssi_last, " dBm")}`, source: row.source_id, observed_at: row.observed_at });
    });
    correlations.filter((row) => row.status === "matched").forEach((row) => {
      if (positions.has(row.thread_id) && positions.has(row.matter_id)) edges.push({ from: positions.get(row.thread_id), to: positions.get(row.matter_id), type: "inferred", label: "Scoped identity match", source: "cross-layer", observed_at: this.snapshot.observed_at });
    });
    matter.filter((row) => row.bridge_parent_node_id).forEach((row) => {
      const parent = matter.find((candidate) => candidate.node_id === row.bridge_parent_node_id && candidate.endpoint === 0);
      if (parent && positions.has(parent.id)) edges.push({ from: positions.get(parent.id), to: positions.get(row.id), type: "bridge", label: "Bridge endpoint", source: row.source_id, observed_at: row.observed_at });
    });
    return { nodes, edges };
  }

  edgeSvg(edge) {
    const midX = (edge.from.x + edge.to.x) / 2;
    const midY = (edge.from.y + edge.to.y) / 2;
    return `<g class="edge ${edge.type}"><line x1="${edge.from.x}" y1="${edge.from.y}" x2="${edge.to.x}" y2="${edge.to.y}"/><rect x="${midX - 64}" y="${midY - 12}" width="128" height="24" rx="12"/><text x="${midX}" y="${midY + 4}">${esc(edge.label)}</text></g>`;
  }

  nodeSvg(node) {
    const selected = this.selected?.id === node.id;
    const state = node.status || (node.available === false ? "offline" : "ok");
    const icon = node.kind === "router" ? "R" : node.kind === "child" ? (node.sleepy ? "Z" : "C") : "M";
    return `<g class="graph-node ${node.kind} ${esc(state)} ${selected ? "selected" : ""}" transform="translate(${node.x} ${node.y})" tabindex="0" role="button" aria-label="${esc(node.label)}, ${esc(statusLabel(state))}" data-kind="${node.kind}" data-id="${esc(node.id)}"><circle r="34"/><text class="icon" y="7">${icon}</text><text class="label" y="57">${esc(node.label)}</text><text class="metric" y="76">${esc(node.kind === "matter" ? statusLabel(state) : `LQI ${display(node.link_quality_in)}`)}</text></g>`;
  }

  topologyAlternative(graph) {
    return `<div class="tablewrap"><table><thead><tr><th>From</th><th>To</th><th>Evidence type</th><th>Metric</th><th>Source</th><th>Observed</th></tr></thead><tbody>${graph.edges.map((edge) => `<tr><td>${esc(edge.from.label)}</td><td>${esc(edge.to.label)}</td><td>${esc(edge.type)}</td><td>${esc(edge.label)}</td><td>${esc(edge.source)}</td><td>${esc(edge.observed_at)}</td></tr>`).join("") || this.emptyRow(6)}</tbody></table></div>`;
  }

  historyView() {
    const incidents = [...(this.history.incidents || [])].reverse();
    return `<section class="panel"><div class="panelhead"><div><p class="eyebrow">OBSERVED CHANGES</p><h2>Incident timeline</h2></div><span>${this.history.snapshots?.length || 0} retained snapshots · bounded local history</span></div>
      <div class="timeline">${incidents.map((incident) => `<article class="incident ${esc(incident.severity)}"><div class="timeline-mark"></div><div><div class="incident-head"><strong>${esc(incident.summary)}</strong>${this.badge(incident.confidence)}</div><p>${esc(incident.before)} → ${esc(incident.after)}</p><small>${esc(incident.observed_at)} · ${esc(incident.source_id)} · ${esc(incident.kind)}</small></div></article>`).join("") || `<div class="empty-state"><strong>No observed changes yet.</strong><p>${this.snapshot.fixture_mode === false ? "Refresh evidence after a real state change; gaps and source failures remain separate from device health." : "Use “Refresh fixture” to advance to the parent-change and separate Matter-failure snapshot."}</p></div>`}</div>
      <div class="explain"><strong>Failure-layer rule</strong><p>A Thread parent change and a Matter availability failure are separate incidents unless evidence proves a relationship. This timeline refuses to blame the mesh for an unrelated Matter-over-Wi-Fi failure.</p></div>
    </section>`;
  }

  inspector() {
    const record = this.selectedRecord();
    if (!record) return `<aside class="inspector empty-inspector" tabindex="-1"><p class="eyebrow">INSPECTOR</p><h2>Select a record</h2><p>Choose a source, table row, or map node. You’ll get the observer, direction, timestamp, available metrics, confidence and next useful check.</p></aside>`;
    const fields = Object.entries(record).filter(([key]) => !["_kind", "clusters", "attribute_errors"].includes(key));
    let next = "Compare this observation with the prior snapshot and verify the reporting source is current.";
    if (record._kind === "child" && record.sleepy) next = "Check child age against its timeout and poll period before declaring it offline.";
    if (record._kind === "child" && record.link_quality_in <= 1) next = "Compare the child’s reported inbound quality with its parent’s neighbor evidence; one direction is not the whole link.";
    if (record._kind === "matter" && record.available === false) next = record.transport === "thread" ? "Confirm Thread path and border routing before re-interviewing Matter." : `This is Matter over ${record.transport}; inspect controller reachability without blaming Thread.`;
    if (record._kind === "source" && record.status !== "ok") next = "Restore source visibility first. Device rows may be last-known rather than confirmed unhealthy.";
    return `<aside class="inspector has-record" tabindex="-1"><button id="inspector-close" class="inspector-close" aria-label="Close inspector and return to the selected record">← Back</button><p class="eyebrow">${esc(record._kind.toUpperCase())} INSPECTOR</p><h2>${esc(record.label || record.ha_name || record.id)}</h2><div class="inspector-state">${this.badge(record.status || "unknown")}<span>Observed ${esc(display(record.observed_at))}</span></div><dl>${fields.map(([key, value]) => `<div><dt>${esc(key.replaceAll("_", " "))}</dt><dd>${esc(Array.isArray(value) ? value.join(", ") : typeof value === "object" ? JSON.stringify(value) : display(value))}</dd></div>`).join("")}</dl><div class="next-check"><strong>Next useful check</strong><p>${esc(next)}</p></div></aside>`;
  }

  bindEvents() {
    this.shadowRoot.querySelectorAll("[data-tab]").forEach((button) => button.addEventListener("click", () => { this.tab = button.dataset.tab; this.render(); }));
    this.shadowRoot.getElementById("search")?.addEventListener("input", (event) => { this.query = event.target.value; this.render(); });
    this.shadowRoot.getElementById("source-filter")?.addEventListener("change", (event) => { this.sourceFilter = event.target.value; this.render(); });
    this.shadowRoot.getElementById("status-filter")?.addEventListener("change", (event) => { this.statusFilter = event.target.value; this.render(); });
    this.shadowRoot.getElementById("refresh")?.addEventListener("click", () => this.refreshEvidence());
    this.shadowRoot.getElementById("export")?.addEventListener("click", () => this.exportData());
    this.shadowRoot.getElementById("inspector-close")?.addEventListener("click", () => this.closeInspector());
    this.shadowRoot.getElementById("zoom-in")?.addEventListener("click", () => { this.zoom = Math.min(1.75, this.zoom + 0.25); this.render(); });
    this.shadowRoot.getElementById("zoom-out")?.addEventListener("click", () => { this.zoom = Math.max(0.75, this.zoom - 0.25); this.render(); });
    this.shadowRoot.getElementById("zoom-reset")?.addEventListener("click", () => { this.zoom = 1; this.render(); });
    this.shadowRoot.querySelectorAll("[data-sort-table]").forEach((button) => button.addEventListener("click", () => this.setSort(button.dataset.sortTable, button.dataset.sortKey)));
    this.shadowRoot.querySelectorAll("[data-kind][data-id]").forEach((row) => {
      const choose = () => this.select(row.dataset.kind, row.dataset.id);
      row.addEventListener("click", choose);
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
      .line { width:26px; height:3px; background:var(--green); } .line.weak { background:var(--amber); } .line.inferred { background:repeating-linear-gradient(90deg,var(--violet) 0 5px,transparent 5px 9px); }
      .nodekey { width:13px; height:13px; border-radius:50%; background:var(--blue); } .nodekey.child { background:var(--cyan); } .nodekey.matter { background:var(--violet); border-radius:4px; }
      .mapwrap { overflow:auto; background:radial-gradient(circle at center,#132843 0,#091322 68%); }
      svg { display:block; min-width:820px; width:100%; height:auto; aspect-ratio:1120/650; }
      .zones rect { fill:rgba(14,25,42,.5); stroke:#30405b; stroke-dasharray:5 7; } .zones text { fill:#71829e; font-size:12px; font-weight:800; letter-spacing:1.5px; }
      .edge line { stroke-width:3; } .edge.strong line { stroke:var(--green); } .edge.weak line { stroke:var(--amber); } .edge.inferred line { stroke:var(--violet); stroke-dasharray:8 8; } .edge.bridge line { stroke:var(--blue); stroke-dasharray:3 6; }
      .edge rect { fill:#0c1727; stroke:#31435f; } .edge text { fill:#c4d0e1; text-anchor:middle; font-size:10px; }
      .graph-node { cursor:pointer; } .graph-node circle { fill:#182942; stroke-width:3; stroke:var(--blue); } .graph-node.child circle { stroke:var(--cyan); } .graph-node.matter circle { stroke:var(--violet); } .graph-node.offline circle { stroke:var(--red); } .graph-node.selected circle { stroke:#fff; stroke-width:5; filter:url(#glow); }
      .graph-node .icon { fill:#fff; text-anchor:middle; font-size:19px; font-weight:900; } .graph-node .label { fill:#f3f6fb; text-anchor:middle; font-size:11px; font-weight:700; } .graph-node .metric { fill:#93a5bf; text-anchor:middle; font-size:9px; }
      .mapnote { color:var(--muted); padding:12px 16px; font-size:.72rem; line-height:1.5; }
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
