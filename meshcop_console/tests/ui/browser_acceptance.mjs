// Browser acceptance tests for the MeshCoP Console App UI.
//
// Fixture-only: this script starts the App server locally with
// MCC_DEV_ALLOW_LOCAL=1 and a temporary data root, then drives it through a
// local proxy that emulates the Home Assistant Supervisor ingress layer
// (strips a randomized prefix and sets X-Forwarded-Prefix). No live router,
// Thread network, Matter Server, or production Home Assistant is touched.
//
// Run:
//   cd meshcop_console/tests/ui
//   npm install
//   MCC_CHROME=/path/to/chrome node browser_acceptance.mjs
//
// MCC_CHROME defaults to /opt/meta-chromium/chrome, then google-chrome.
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import puppeteer from "puppeteer-core";

const uiDir = path.dirname(fileURLToPath(import.meta.url));
const appRoot = path.resolve(uiDir, "..", "..", "app");
const shotDir = path.join(uiDir, "screenshots");
fs.mkdirSync(shotDir, { recursive: true });

const failures = [];
const check = (name, condition, detail = "") => {
  if (condition) console.log(`PASS ${name}`);
  else { console.log(`FAIL ${name} ${detail}`); failures.push(name); }
};

const freePort = () => new Promise((resolve) => {
  const srv = http.createServer();
  srv.listen(0, "127.0.0.1", () => { const p = srv.address().port; srv.close(() => resolve(p)); });
});

const waitFor = async (fn, timeout = 8000, step = 100) => {
  const start = Date.now();
  for (;;) {
    if (await fn()) return true;
    if (Date.now() - start > timeout) return false;
    await new Promise((r) => setTimeout(r, step));
  }
};

// --- App server (fixture mode, temp data root) -----------------------------
const dataRoot = fs.mkdtempSync(path.join("/tmp/", "tmw-ui-data-"));
fs.writeFileSync(path.join(dataRoot, "options.json"), '{"provider_mode":"fixture","retention":4}');
const serverPort = await freePort();
const serverScript = `from server import WorkbenchServer,WorkbenchState; WorkbenchServer(('127.0.0.1',${serverPort}),WorkbenchState()).serve_forever()`;
const server = spawn("python3", ["-c", serverScript], {
  cwd: appRoot,
  env: {
    ...process.env,
    PYTHONPATH: appRoot,
    MCC_DATA_ROOT: dataRoot,
    MCC_OPTIONS_PATH: path.join(dataRoot, "options.json"),
    MCC_DEV_ALLOW_LOCAL: "1",
  },
  stdio: "ignore",
});

// --- Supervisor-ingress-emulating proxy with a randomized prefix -----------
const prefix = `/api/hassio_ingress/${crypto.randomBytes(6).toString("hex")}`;
const proxyPort = await freePort();
const proxy = http.createServer((req, res) => {
  if (!req.url.startsWith(prefix)) { res.writeHead(404); res.end(); return; }
  const upstream = http.request(
    { host: "127.0.0.1", port: serverPort, path: req.url.slice(prefix.length) || "/", method: req.method,
      headers: { ...req.headers, "x-forwarded-prefix": prefix, host: `127.0.0.1:${serverPort}` } },
    (up) => { res.writeHead(up.statusCode, up.headers); up.pipe(res); },
  );
  upstream.on("error", () => { res.writeHead(502); res.end(); });
  req.pipe(upstream);
});
await new Promise((r) => proxy.listen(proxyPort, "127.0.0.1", r));
const origin = `http://127.0.0.1:${proxyPort}`;
const appUrl = `${origin}${prefix}/`;

const chromePath = process.env.MCC_CHROME
  || (fs.existsSync("/opt/meta-chromium/chrome") ? "/opt/meta-chromium/chrome" : "google-chrome");

let browser;
try {
  check("server starts", await waitFor(async () => {
    try { return (await fetch(`http://127.0.0.1:${serverPort}/health`)).ok; } catch { return false; }
  }));

  browser = await puppeteer.launch({
    executablePath: chromePath,
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });

  const requests = [];
  const page = await browser.newPage();
  page.on("request", (r) => requests.push(r.url()));
  await page.setViewport({ width: 1440, height: 1000 });
  const downloads = fs.mkdtempSync(path.join("/tmp/", "tmw-ui-dl-"));
  const cdp = await page.createCDPSession();
  await cdp.send("Browser.setDownloadBehavior", { behavior: "allow", downloadPath: downloads, eventsEnabled: true });

  await page.goto(appUrl, { waitUntil: "networkidle0", timeout: 20000 });
  await page.evaluate(() => {
    const panel = document.querySelector("meshcop-console-panel");
    window.__panel = panel;
    window.__q = (s) => panel.shadowRoot.querySelector(s);
    window.__qa = (s) => [...panel.shadowRoot.querySelectorAll(s)];
  });
  check("desktop: UI loads under randomized ingress prefix", await waitFor(() =>
    page.evaluate(() => Boolean(window.__q("#refresh")))));
  check("desktop: base href carries the ingress prefix", await page.evaluate(
    (expected) => document.baseURI === expected, appUrl));
  check("desktop: no external requests", requests.every((u) => u.startsWith(origin) || u.startsWith("blob:") || u === "about:blank"),
    requests.filter((u) => !u.startsWith(origin)).join(","));
  check("desktop: inventory tables populated", await page.evaluate(() =>
    window.__qa('tr[data-kind="router"]').length > 0
    && window.__qa('tr[data-kind="child"]').length > 0
    && window.__qa('tr[data-kind="matter"]').length > 0));
  check("desktop: concise live-status region, workspace not aria-live", await page.evaluate(() => {
    const live = window.__q("#live-status");
    return live && live.getAttribute("role") === "status"
      && live.textContent.trim().length > 0 && live.textContent.trim().length < 220
      && window.__q(".workspace").getAttribute("aria-live") === null;
  }));

  // Search: caret position must survive re-rendering.
  await page.evaluate(() => window.__q("#search").focus());
  await page.keyboard.type("sleepy");
  await page.evaluate(() => window.__q("#search").setSelectionRange(2, 2));
  await page.keyboard.type("X");
  check("desktop: search caret preserved across render", await page.evaluate(() => {
    const input = window.__q("#search");
    return input.value === "slXeepy" && input.selectionStart === 3;
  }));
  await page.evaluate(() => { window.__panel.query = ""; window.__panel.render(); });

  // Filters and sorting via the component's own row pipeline.
  check("desktop: status filter applies", await page.evaluate(() => {
    window.__panel.statusFilter = "ok"; window.__panel.render();
    const rows = window.__panel.rows("children");
    const applies = rows.every((r) => r.status === "ok");
    window.__panel.statusFilter = "all"; window.__panel.render();
    return applies;
  }));
  const orderA = await page.evaluate(() => window.__panel.rows("children").map((r) => r.id));
  // Focus first, like a real activation: a bare synthetic .click() does not
  // move focus in Chromium, and focus preservation starts from there.
  await page.evaluate(() => { const b = window.__q('[data-sort-table="children"][data-sort-key="child_id"]'); b.focus(); b.click(); });
  await page.evaluate(() => { const b = window.__q('[data-sort-table="children"][data-sort-key="child_id"]'); b.focus(); b.click(); });
  const orderB = await page.evaluate(() => window.__panel.rows("children").map((r) => r.id));
  check("desktop: sorting reverses row order", JSON.stringify(orderB) === JSON.stringify([...orderA].reverse()),
    `${orderA} vs ${orderB}`);
  check("desktop: focus stays on sort button after sorting", await page.evaluate(() =>
    window.__panel.shadowRoot.activeElement?.dataset?.sortTable === "children"));

  // Inspector: open with keyboard, Escape closes, focus returns to the row.
  const childId = await page.evaluate(() => {
    const row = window.__q('tr[data-kind="child"]');
    row.focus();
    return row.dataset.id;
  });
  await page.keyboard.press("Enter");
  check("desktop: inspector opens from keyboard", await waitFor(() =>
    page.evaluate(() => Boolean(window.__q(".inspector.has-record")))));
  await page.keyboard.press("Escape");
  check("desktop: Escape closes inspector and restores focus to row", await page.evaluate((id) =>
    window.__panel.selected === null
    && window.__panel.shadowRoot.activeElement?.dataset?.id === id, childId));

  // Inspector: visible Back control closes it too.
  await page.evaluate(() => window.__q('tr[data-kind="child"]').click());
  await waitFor(() => page.evaluate(() => Boolean(window.__q("#inspector-close"))));
  await page.evaluate(() => window.__q("#inspector-close").click());
  check("desktop: Back control closes inspector and restores focus", await page.evaluate((id) =>
    window.__panel.selected === null
    && window.__panel.shadowRoot.activeElement?.dataset?.id === id, childId));

  // Topology: nodes selectable, table alternative present.
  await page.evaluate(() => window.__q('[data-tab="topology"]').click());
  check("desktop: topology renders nodes and table alternative", await page.evaluate(() =>
    window.__qa(".graph-node").length > 0 && Boolean(window.__q(".table-alternative table"))));
  await page.evaluate(() => { const n = window.__q(".graph-node"); n.focus(); });
  await page.keyboard.press("Enter");
  check("desktop: topology node opens inspector", await waitFor(() =>
    page.evaluate(() => Boolean(window.__q(".inspector.has-record")))));
  await page.keyboard.press("Escape");
  await page.screenshot({ path: path.join(shotDir, "desktop-topology.png") });

  // History: empty before refresh, two separate incidents after.
  await page.evaluate(() => window.__q('[data-tab="history"]').click());
  check("desktop: history empty before refresh", await page.evaluate(() =>
    window.__q(".timeline").textContent.includes("No observed changes yet")));
  await page.evaluate(() => window.__q('[data-tab="inventory"]').click());
  await page.evaluate(() => { const b = window.__q("#refresh"); b.focus(); b.click(); });
  check("desktop: refresh advances to fixture snapshot 2", await waitFor(() =>
    page.evaluate(() => window.__panel.snapshot?.snapshot_id === "fixture-2")));
  check("desktop: focus returns to Refresh after refresh", await page.evaluate(() =>
    window.__panel.shadowRoot.activeElement?.id === "refresh"));
  await page.screenshot({ path: path.join(shotDir, "desktop-inventory.png") });
  await page.evaluate(() => window.__q('[data-tab="history"]').click());
  check("desktop: parent change and Matter failure stay separate incidents", await page.evaluate(() => {
    const kinds = new Set(window.__panel.history.incidents.map((i) => i.kind));
    return kinds.has("thread_parent_change") && kinds.has("matter_availability_failure")
      && window.__qa(".incident").length >= 2;
  }));

  // Export: real download of the exact redacted JSON, no WebDriver bypass.
  await page.evaluate(() => window.__q("#export").click());
  const downloadPath = path.join(downloads, "meshcop-console-redacted.json");
  check("export: download file created", await waitFor(() => fs.existsSync(downloadPath), 6000));
  if (fs.existsSync(downloadPath)) {
    const text = fs.readFileSync(downloadPath, "utf8");
    const data = JSON.parse(text);
    const lower = text.toLowerCase();
    check("export: no planted secrets in download",
      !["dataset", "pskc", "token", "password", "aa:00:00"].some((s) => lower.includes(s)));
    check("export: joins preserved inside the export",
      data.children?.[0]?.id === data.correlations?.[0]?.thread_id);
    check("export: success reported only after download created", await page.evaluate(() =>
      window.__panel.getAttribute("data-exported") === "true"));
  }

  // Phone viewport: inspector becomes an intentional bottom sheet.
  const phone = await browser.newPage();
  await phone.setViewport({ width: 390, height: 844, isMobile: true, hasTouch: true });
  await phone.goto(appUrl, { waitUntil: "networkidle0", timeout: 20000 });
  await phone.evaluate(() => {
    const panel = document.querySelector("meshcop-console-panel");
    window.__panel = panel;
    window.__q = (s) => panel.shadowRoot.querySelector(s);
  });
  check("phone: UI loads", await waitFor(() =>
    phone.evaluate(() => Boolean(window.__q("#refresh")))));
  await phone.evaluate(() => window.__q('tr[data-kind="router"]').click());
  check("phone: inspector is a bottom sheet", await waitFor(() =>
    phone.evaluate(() => {
      const el = window.__q(".inspector.has-record");
      return el && getComputedStyle(el).position === "fixed";
    })));
  await phone.screenshot({ path: path.join(shotDir, "phone-inspector.png") });

  // Reduced motion preference must not break loading.
  await page.emulateMediaFeatures([{ name: "prefers-reduced-motion", value: "reduce" }]);
  await page.reload({ waitUntil: "networkidle0" });
  check("desktop: loads with reduced motion", await waitFor(() =>
    page.evaluate(() => Boolean(document.querySelector("meshcop-console-panel")?.shadowRoot?.querySelector("#refresh")))));
} finally {
  if (browser) await browser.close();
  proxy.close();
  server.kill("SIGTERM");
  fs.rmSync(dataRoot, { recursive: true, force: true });
}

console.log(failures.length ? `\n${failures.length} FAILURES: ${failures.join("; ")}` : "\nALL BROWSER CHECKS PASSED");
process.exit(failures.length ? 1 : 0);
