/* Google Maps Scraper GUI front end */
const $ = (id) => document.getElementById(id);
const S = {
  queriesFile: "queries.txt",
  run: null,
  lastState: "idle",
  browseDir: "",
  browseKind: "queries",   // queries | proxy
  shownLatest: false,
  latestPath: "",
  elapsedBase: 0,
  elapsedAt: 0,
};

async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(path, opt);
  return r.json();
}

let toastTimer;
function toast(msg, err) {
  const t = $("toast");
  t.textContent = msg;
  t.className = "toast" + (err ? " err" : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 3200);
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

const NUM_KEYS = ["max_results", "concurrency", "delay_min", "delay_max", "query_delay_min", "query_delay_max",
                  "retries", "captcha_backoff", "timeout"];
const STR_SET = ["output", "output_mode", "hl", "gl", "proxy_file"];

function queryLines() {
  return $("queries").value.split("\n").map((l) => l.trim()).filter((l) => l && !l.startsWith("#"));
}

const fmtN = (n) => Number(n || 0).toLocaleString("en-US");

function updateQueryCount() {
  const n = new Set(queryLines().map((q) => q.toLowerCase())).size;
  $("queryCount").textContent = fmtN(n) + (n === 1 ? " search" : " searches");
  $("queries").classList.toggle("many", n > 300);
  updateResumeTip(n);
}

const BIG_RUN = 100;
function updateResumeTip(n) {
  const tip = $("resumeTip");
  const row = $("resume").closest(".switch-row");
  if (n >= BIG_RUN) {
    const on = $("resume").checked;
    tip.hidden = false;
    tip.innerHTML = on
      ? "<b>Resume is on.</b> " + fmtN(n) + " searches: if the run is stopped (or the computer restarts), press Start scraping again with Resume on and it continues with the searches that aren't finished yet."
      : "<b>Recommended for big runs:</b> turn on <b>Resume</b> before starting " + fmtN(n) + " searches, so a stopped run can continue later where it left off instead of starting over.";
    row.classList.toggle("rec", !on);
  } else {
    tip.hidden = true;
    row.classList.remove("rec");
  }
}

function settingsData() {
  const s = {};
  NUM_KEYS.forEach((k) => { const v = $(k).value.trim(); if (v !== "") s[k] = Number(v); });
  STR_SET.forEach((k) => (s[k] = $(k).value.trim()));
  s.headless = !$("headed").checked;
  ["details", "dedupe", "skip_sponsored", "stop_on_captcha", "block_resources"].forEach((k) => (s[k] = $(k).checked));
  s.resume = $("resume").checked;
  s.proxies = $("proxies").value.split("\n").map((l) => l.trim()).filter((l) => l && !l.startsWith("#"));
  return s;
}

function fillSettings(c) {
  NUM_KEYS.forEach((k) => { if (c[k] !== undefined && c[k] !== null) $(k).value = c[k]; });
  STR_SET.forEach((k) => ($(k).value = c[k] ?? ""));
  $("headed").checked = c.headless === false;
  ["details", "dedupe", "skip_sponsored", "stop_on_captcha", "block_resources"].forEach((k) => ($(k).checked = !!c[k]));
  $("resume").checked = !!c.resume;
  $("proxies").value = (c.proxies || []).join("\n");
  const np = (c.proxies || []).length;
  $("proxyHint").textContent = np || c.proxy_file ? (np + " in list" + (c.proxy_file ? " + file" : "")) : "optional";
  if (np || c.proxy_file) $("proxyDetails").open = true;
}

function showQueriesFile() {
  const p = S.queriesFile || "queries.txt";
  $("qfName").textContent = p.split(/[\\/]/).pop();
  $("qfPath").textContent = p;
  $("qfChip").title = p;
}

// ---------------- init ----------------
async function loadState(keepQueries) {
  const st = await api("/api/state");
  if (!keepQueries) {
    $("queries").value = (st.queries || []).join("\n");
    S.queriesFile = st.queries_file || "queries.txt";
    showQueriesFile();
  }
  updateQueryCount();
  fillSettings(st.settings || {});
  const note = $("inlineNote");
  if ((st.inline_queries || []).length) {
    note.hidden = false;
    note.textContent = "config.yaml also lists " + st.inline_queries.length + " search(es) under \"queries:\". They are included above; saving moves the whole list into " + (st.queries_file || "queries.txt") + ".";
  } else note.hidden = true;
  return st;
}

async function init() {
  const st = await loadState(false);
  if (st.run && st.run.state !== "idle") renderRun(st.run);
  else await showLatest();
  poll();
}

async function showLatest() {
  const r = await api("/api/latest");
  if (S.run && S.run.state !== "idle") return;
  if (r.path && r.rows) {
    S.shownLatest = true;
    S.latestPath = r.path;
    renderResults(r.results, "Last CSV · " + r.rows + " rows");
    $("outPath").textContent = "Latest CSV: " + r.path;
  }
}

// ---------------- queries ----------------
async function saveQueries(silent) {
  const r = await api("/api/save_queries", { queries: $("queries").value, queries_file: S.queriesFile });
  if (r.error) { toast(r.error, true); return false; }
  $("queries").value = (r.queries || []).join("\n");
  S.queriesFile = r.queries_file || S.queriesFile;
  showQueriesFile();
  updateQueryCount();
  $("inlineNote").hidden = true;
  if (!silent) {
    $("qNote").textContent = "Saved to " + S.queriesFile.split(/[\\/]/).pop();
    setTimeout(() => ($("qNote").textContent = ""), 2500);
  }
  return true;
}

async function loadQueriesFile(path) {
  const r = await api("/api/queries?path=" + encodeURIComponent(path || S.queriesFile));
  if (r.error) { toast(r.error, true); return; }
  $("queries").value = (r.queries || []).join("\n");
  if (path) S.queriesFile = path;
  showQueriesFile();
  updateQueryCount();
  toast("Loaded " + (r.queries || []).length + " searches from " + (path || S.queriesFile).split(/[\\/]/).pop());
}

// ---------------- run rendering ----------------
const STATE_LABEL = { idle: "Idle", running: "Scraping", stopping: "Stopping…", finished: "Finished", stopped: "Stopped", failed: "Failed" };
const PILL_TEXT = { idle: "Ready", running: "Scraping Google Maps", stopping: "Stopping…", finished: "Finished", stopped: "Stopped · rows kept", failed: "Failed" };
const QSTATUS = { queued: "Queued", running: "Scraping…", done: "Done", failed: "Failed", skipped: "Skipped (resume)", interrupted: "Interrupted", not_run: "Not run" };

function fmtTime(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(s).padStart(2, "0");
}

function renderRun(run) {
  S.run = run;
  const st = run.state || "idle";
  const busy = run.running || st === "stopping";
  $("statusPill").dataset.s = st;
  $("statusPillText").textContent = PILL_TEXT[st] || st;
  $("stateBadge").dataset.s = st;
  $("stateBadge").textContent = STATE_LABEL[st] || st;
  $("startBtn").disabled = busy;
  $("stopBtn").disabled = !run.running || st === "stopping";
  $("startLabel").textContent = busy ? "Scraping…" : "Start scraping";
  document.querySelectorAll(".left input, .left textarea, .left select, .left button, #resume").forEach((el) => (el.disabled = busy));

  if (st === "idle") return;
  const total = run.total_queries || 0, done = run.done_queries || 0;
  $("statQuery").textContent = run.current || (st === "running" ? "Starting…" : "—");
  $("statQuery").title = run.current || "";
  $("statRows").textContent = run.rows ?? 0;
  $("statDone").textContent = done + " / " + total;
  S.elapsedBase = run.elapsed || 0; S.elapsedAt = Date.now(); S.elapsedLive = busy;
  $("statTime").textContent = fmtTime(run.elapsed);
  const pct = total ? Math.round((done / total) * 100) : 0;
  $("barFill").style.width = (st === "finished" ? 100 : pct) + "%";
  $("progressText").textContent = (st === "finished" ? 100 : pct) + "%";

  const titles = {
    running: ["Scraping " + (run.current ? "“" + run.current + "”" : "…"), "Rows are written to the CSV as they are found."],
    stopping: ["Stopping…", "Closing the browser. Everything written so far stays in the CSV."],
    finished: ["Finished", (run.summary && run.summary.rows !== undefined ? run.summary.rows + " rows written to the CSV." : "Run complete.")],
    stopped: ["Stopped", "Rows scraped before stopping are saved in the CSV." + (run.summary && run.summary.rows !== undefined ? "" : "")],
    failed: ["Run failed", "See the activity log for details. Rows written so far are kept."],
  };
  const t = titles[st] || ["Ready to scrape", ""];
  $("runTitle").textContent = t[0];
  $("runSub").textContent = t[1];
  const pn = $("progressNote");
  pn.hidden = !run.note;
  pn.textContent = run.note || "";

  const counts = run.status_counts ? Object.assign({}, run.status_counts) : {};
  if (!run.status_counts) (run.queries || []).forEach((q) => (counts[q.status] = (counts[q.status] || 0) + 1));
  const chips = [];
  Object.entries(counts).forEach(([k, v]) => chips.push('<span class="chip">' + esc(QSTATUS[k] || k) + "<b>" + v + "</b></span>"));
  if (run.summary && run.summary.captchas) chips.push('<span class="chip">Captchas<b>' + run.summary.captchas + "</b></span>");
  if (run.summary && run.summary.duplicates) chips.push('<span class="chip">Duplicates skipped<b>' + run.summary.duplicates + "</b></span>");
  $("chips").innerHTML = chips.join("");

  const ql = $("qlist");
  const listed = run.queries_listed || (run.queries || []).length;
  const capped = listed > (run.queries || []).length;
  if (listed > 1 || (run.queries || []).some((q) => q.status !== "queued")) {
    ql.hidden = false;
    const note = capped ? '<div class="qlist-note">Showing ' + fmtN(run.queries.length) + " of " + fmtN(listed) +
      " searches (running, recently finished and next up). The counters above cover all " + fmtN(listed) + " searches.</div>" : "";
    ql.innerHTML = note + run.queries.map((q) => '<div class="qitem"><span class="qn" title="' + esc(q.query) + '">' + esc(q.query) + '</span>' +
      (q.note ? '<span class="qr">' + esc(q.note) + "</span>" : "") +
      '<span class="qr">' + (q.rows_in_csv !== undefined ? q.rows_in_csv + " rows" : "") + "</span>" +
      '<span class="qs ' + esc(q.status) + '">' + esc(QSTATUS[q.status] || q.status) + "</span></div>").join("");
  } else ql.hidden = true;

  renderResults(run.results || [], (run.results || []).length + " rows");
  $("outPath").textContent = run.output_csv ? "Output CSV: " + run.output_csv : "";
  const log = $("log");
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent = (run.log || []).join("\n");
  if (atBottom) log.scrollTop = log.scrollHeight;
}

function hostOf(u) {
  try { return new URL(u).hostname.replace(/^www\./, ""); } catch (e) { return u; }
}

function renderResults(rows, label) {
  const f = ($("filter").value || "").trim().toLowerCase();
  const list = f ? rows.filter((r) => [r.name, r.category, r.phone, r.website, r.address, r.query].join(" ").toLowerCase().includes(f)) : rows;
  $("resultsCount").textContent = label ? "· " + label + (f ? " · " + list.length + " shown" : "") : "";
  const body = $("resultsBody");
  if (!rows.length) {
    body.innerHTML = '<tr class="empty"><td colspan="7">' + (S.run && S.run.running ? "Waiting for the first results…" : "No results yet. Add searches and press Start scraping.") + "</td></tr>";
    return;
  }
  const wrap = body.closest(".table-wrap");
  const stick = wrap.scrollTop + wrap.clientHeight >= wrap.scrollHeight - 30;
  body.innerHTML = list.map((r, i) => {
    const rating = r.rating ? '<span class="rating">' + esc(r.rating) + (r.review_count ? ' <span class="rc">(' + esc(r.review_count) + ")</span>" : "") + "</span>" : '<span class="muted">—</span>';
    const web = r.website ? '<a class="web" data-url="' + esc(r.website) + '" title="' + esc(r.website) + '">' + esc(hostOf(r.website)) + "</a>" : '<span class="muted">—</span>';
    return "<tr><td class='c-n'>" + (i + 1) + "</td>" +
      "<td class='biz'><div class='ell name' title='" + esc(r.name) + (r.query ? " · " + esc(r.query) : "") + "'>" + esc(r.name) + "</div><div class='ell addr' title='" + esc(r.address) + "'>" + (r.address ? esc(r.address) : "No address listed") + "</div></td>" +
      "<td class='ell' title='" + esc(r.category) + "'>" + esc(r.category) + "</td>" +
      "<td>" + rating + "</td>" +
      "<td class='phone'>" + (r.phone ? esc(r.phone) : '<span class="muted">—</span>') + "</td>" +
      "<td class='ell'>" + web + "</td>" +
"</tr>";
  }).join("");
  if (stick && S.run && S.run.running) wrap.scrollTop = wrap.scrollHeight;
}

async function poll() {
  try {
    const run = await api("/api/status");
    const prev = S.lastState;
    renderRun(run);
    if (["running", "stopping"].includes(prev) && !["running", "stopping"].includes(run.state)) {
      if (run.state === "finished") toast("Scrape finished: " + run.rows + " rows in the CSV.");
      else if (run.state === "stopped") toast("Scrape stopped. " + run.rows + " rows kept in the CSV.");
      else if (run.state === "failed") toast("Scrape failed. See the activity log.", true);
    }
    S.lastState = run.state;
  } catch (e) { /* server gone */ }
  setTimeout(poll, S.run && S.run.running ? 1000 : 2500);
}

setInterval(() => {
  if (S.elapsedLive) $("statTime").textContent = fmtTime(S.elapsedBase + (Date.now() - S.elapsedAt) / 1000);
}, 1000);

// ---------------- file browser ----------------
async function browse(dir) {
  const kind = S.browseKind === "proxy" ? "proxy" : "txt";
  const r = await api("/api/browse?kind=" + kind + "&dir=" + encodeURIComponent(dir || ""));
  S.browseDir = r.dir;
  $("dirLabel").textContent = r.dir;
  $("fileList").innerHTML = (r.items || []).map((it) =>
    '<div class="fileitem" data-path="' + esc(it.path) + '" data-dir="' + (it.dir ? 1 : 0) + '"><span class="k">' + (it.dir ? "▸" : "·") + "</span>" + esc(it.name) + "</div>").join("")
    || '<div class="fileitem muted">No matching files here</div>';
  $("fileList").dataset.parent = r.parent;
  $("fileList").dataset.home = r.home;
}

function openBrowser(kind) {
  S.browseKind = kind;
  $("fileModalTitle").textContent = kind === "proxy" ? "Choose a proxy file" : "Choose a queries file";
  $("uploadBtn").hidden = kind === "proxy";
  $("fileModal").hidden = false;
  browse(S.browseDir);
}

async function pickFile(path) {
  $("fileModal").hidden = true;
  if (S.browseKind === "proxy") {
    $("proxy_file").value = path;
    $("proxyDetails").open = true;
    return;
  }
  await loadQueriesFile(path);
}

// ---------------- events ----------------
document.addEventListener("DOMContentLoaded", () => {
  init();
  $("queries").addEventListener("input", updateQueryCount);
  $("resume").addEventListener("change", updateQueryCount);
  initUsGen();
  $("qSave").onclick = () => saveQueries(false);
  $("qReload").onclick = () => loadQueriesFile("");
  $("qfChoose").onclick = () => openBrowser("queries");
  $("pfChoose").onclick = () => openBrowser("proxy");
  $("upBtn").onclick = () => browse($("fileList").dataset.parent);
  $("homeBtn").onclick = () => browse($("fileList").dataset.home);
  $("fileList").onclick = (e) => {
    const it = e.target.closest(".fileitem");
    if (!it || !it.dataset.path) return;
    if (it.dataset.dir === "1") browse(it.dataset.path); else pickFile(it.dataset.path);
  };
  $("manualUse").onclick = () => { const p = $("manualPath").value.trim(); if (p) pickFile(p); };
  $("uploadBtn").onclick = () => $("fileInput").click();

  async function readTextFile(file) {
    const content = await file.text();
    const r = await api("/api/upload", { name: file.name, content });
    $("queries").value = (r.queries || []).join("\n");
    updateQueryCount();
    $("fileModal").hidden = true;
    toast("Loaded " + (r.queries || []).length + " searches from " + file.name + ". Press Save to file to keep them in " + S.queriesFile.split(/[\\/]/).pop() + ".");
  }
  $("fileInput").onchange = (e) => { const f = e.target.files[0]; if (f) readTextFile(f); e.target.value = ""; };
  const dz = $("dropZone");
  ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("over"); }));
  ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("over"); }));
  dz.addEventListener("drop", (e) => { const f = e.dataTransfer.files[0]; if (f) readTextFile(f); });
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => e.preventDefault());

  $("saveBtn").onclick = async () => {
    const r = await api("/api/save", { settings: settingsData(), queries: $("queries").value, queries_file: S.queriesFile });
    if (r.error) { toast(r.error, true); return; }
    $("savedNote").textContent = "Saved to config.yaml";
    setTimeout(() => ($("savedNote").textContent = ""), 2500);
    await loadState(true);
  };
  $("revertBtn").onclick = async () => { await loadState(false); toast("Reloaded settings and searches from disk."); };

  $("startBtn").onclick = async () => {
    if (!queryLines().length) { toast("Add at least one search query.", true); return; }
    const r = await api("/api/start", {
      queries: $("queries").value, queries_file: S.queriesFile, settings: settingsData(),
      resume: $("resume").checked, save_settings: true, save_queries: true,
    });
    if (r.error) { toast(r.error, true); return; }
    S.shownLatest = false;
    toast("Scrape started.");
    const run = await api("/api/status");
    renderRun(run);
  };
  $("stopBtn").onclick = async () => {
    const r = await api("/api/stop", {});
    if (r.error) toast(r.error, true); else toast("Stopping… rows scraped so far are kept.");
  };
  $("filter").addEventListener("input", () => {
    if (S.run && S.run.state !== "idle") renderResults(S.run.results || [], (S.run.results || []).length + " rows");
    else if (S.shownLatest) showLatest();
  });
  $("resultsBody").onclick = (e) => {
    const a = e.target.closest("[data-url]");
    if (a) api("/api/open", { what: "url", url: a.dataset.url });
  };
  document.querySelectorAll("[data-open]").forEach((b) => (b.onclick = async () => {
    const r = await api("/api/open", { what: b.dataset.open });
    if (r.error) toast(r.error, true);
  }));
  document.querySelectorAll("[data-close]").forEach((b) => (b.onclick = () => ($(b.dataset.close).hidden = true)));
  document.querySelectorAll(".modal-bg").forEach((m) => m.addEventListener("click", (e) => { if (e.target === m) m.hidden = true; }));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") document.querySelectorAll(".modal-bg").forEach((m) => (m.hidden = true)); });
});

// ---------------- US State & City generator ----------------
const G = { states: [], sel: new Set(), timer: null, seq: 0, last: null };

function genParams() {
  return {
    keywords: $("usKeywords").value,
    states: Array.from(G.sel),
    min_population: $("usMinPop").value || 5000,
    sort: $("usSort").value,
  };
}

function renderStateGrid() {
  $("usStates").innerHTML = G.states.map((s) =>
    '<button type="button" class="spill' + (G.sel.has(s.code) ? " on" : "") + '" data-st="' + s.code + '" aria-pressed="' + (G.sel.has(s.code) ? "true" : "false") +
    '" title="' + esc(s.name) + " · " + fmtN(s.cities) + ' cities over 5,000 people">' + s.code + "</button>").join("");
  updateStateCount();
}

function updateStateCount() {
  const n = G.sel.size;
  $("usStateCount").textContent = n === 0 ? "none selected" : (n === G.states.length ? "all " + n + " selected" : n + " of " + G.states.length + " selected");
}

function syncPresets() {
  const v = Number($("usMinPop").value);
  document.querySelectorAll("#usPresets .pchip").forEach((b) => b.classList.toggle("on", Number(b.dataset.pop) === v));
}

async function previewGen() {
  const my = ++G.seq;
  const p = genParams();
  const sum = $("usSummary"), ex = $("usExamples");
  if (!parseKeywordsJs(p.keywords).length || !G.sel.size) {
    sum.classList.remove("err");
    sum.textContent = !parseKeywordsJs(p.keywords).length ? "Enter a keyword and pick states to preview the searches." : "Pick at least one state (or Select all states).";
    ex.innerHTML = "";
    G.last = null;
    return;
  }
  const r = await api("/api/generate-us-queries", Object.assign({ mode: "preview" }, p));
  if (my !== G.seq) return;
  if (r.error) { sum.classList.add("err"); sum.textContent = r.error; ex.innerHTML = ""; G.last = null; return; }
  G.last = r;
  sum.classList.remove("err");
  const kw = r.keywords.length;
  sum.textContent = kw + (kw === 1 ? " keyword" : " keywords") + " × " + fmtN(r.cities) + " cities across " +
    r.states + (r.states === 1 ? " state" : " states") + " = " + fmtN(r.count) + (r.count === 1 ? " search" : " searches") +
    " (" + fmtN(r.min_population) + "+ people)";
  const exs = (r.examples || []).slice();
  const lines = exs.slice(0, 3).map((q) => "<div>" + esc(q) + "</div>");
  if (r.count > 4) lines.push("<div>…</div><div>" + esc(exs[exs.length - 1]) + "</div>");
  else if (r.count === 4) lines.push("<div>" + esc(exs[exs.length - 1]) + "</div>");
  ex.innerHTML = lines.join("");
}

function parseKeywordsJs(s) {
  return String(s || "").split(/[\n,;]+/).map((k) => k.trim()).filter(Boolean);
}

function schedulePreview() {
  clearTimeout(G.timer);
  G.timer = setTimeout(previewGen, 180);
}

async function applyGen(mode) {
  if (!G.last) { await previewGen(); if (!G.last) { toast($("usSummary").textContent, true); return; } }
  const btns = [$("usReplace"), $("usAppend")];
  btns.forEach((b) => (b.disabled = true));
  try {
    const r = await api("/api/generate-us-queries", Object.assign({ mode, queries: $("queries").value, queries_file: S.queriesFile }, genParams()));
    if (r.error) { toast(r.error, true); return; }
    $("queries").value = (r.merged || []).join("\n");
    if (r.queries_file) S.queriesFile = r.queries_file;
    showQueriesFile();
    updateQueryCount();
    $("inlineNote").hidden = true;
    const fname = S.queriesFile.split(/[\\/]/).pop();
    const msg = (mode === "replace" ? "Replaced searches with " : "Added searches · now ") + fmtN((r.merged || []).length) + " searches, saved to " + fname + ".";
    $("qNote").textContent = "Saved to " + fname;
    setTimeout(() => ($("qNote").textContent = ""), 3000);
    toast(msg + ((r.merged || []).length >= BIG_RUN ? " Tip: turn on Resume for big runs." : ""));
  } finally {
    const busy = S.run && (S.run.running || S.run.state === "stopping");
    btns.forEach((b) => (b.disabled = !!busy));
  }
}

async function initUsGen() {
  const r = await api("/api/us-states");
  if (r.error) { $("usSummary").textContent = r.error; return; }
  G.states = (r.states || []).slice().sort((a, b) => a.code.localeCompare(b.code));
  renderStateGrid();
  $("usSource").textContent = "City list: " + (r.vintage || "US Census") + " · U.S. Census Bureau (ACS 5-year population estimates + Gazetteer). " +
    fmtN(r.total_cities) + " cities over 5,000 people in 50 states + DC, bundled offline.";
  $("usStates").onclick = (e) => {
    const b = e.target.closest(".spill");
    if (!b) return;
    const st = b.dataset.st;
    if (G.sel.has(st)) G.sel.delete(st); else G.sel.add(st);
    b.classList.toggle("on", G.sel.has(st));
    b.setAttribute("aria-pressed", G.sel.has(st) ? "true" : "false");
    updateStateCount();
    schedulePreview();
  };
  $("usAll").onclick = () => { G.states.forEach((s) => G.sel.add(s.code)); renderStateGrid(); schedulePreview(); };
  $("usClear").onclick = () => { G.sel.clear(); renderStateGrid(); schedulePreview(); };
  $("usPresets").onclick = (e) => {
    const b = e.target.closest(".pchip");
    if (!b) return;
    $("usMinPop").value = b.dataset.pop;
    syncPresets();
    schedulePreview();
  };
  $("usMinPop").addEventListener("input", () => { syncPresets(); schedulePreview(); });
  $("usKeywords").addEventListener("input", schedulePreview);
  $("usSort").addEventListener("change", schedulePreview);
  $("usReplace").onclick = () => applyGen("replace");
  $("usAppend").onclick = () => applyGen("append");
}
