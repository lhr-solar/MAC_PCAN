"use strict";
/* CAN monitor client: streams from /api/stream (server-sent events), renders the ID table,
   trace and bus events, and posts sends, repeating jobs and settings back to the server. */

const $ = (s, el = document) => el.querySelector(s);
const NBSP = " ";
const TRACE_MAX = 5000;
const TRACE_SHOW = 300;
const CHANGED_MS = 450;

const S = {
  ids: new Map(),          // key -> entry
  order: [],               // sorted keys
  trace: [],
  events: [],
  dbc: { messages: [], files: [] },
  dbcByName: new Map(),
  dbcById: new Map(),
  status: null,
  jobs: [],
  recent: [],
  paused: false,
  pausedNew: 0,
  view: "ids",
  filter: "",
  online: false,
  loaded: false,
  dirtyTrace: true,
  dirtyEvents: true,
};

/* ---- helpers ----------------------------------------------------------------------- */
const esc = (v) => String(v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const keyOf = (f) => (f.x ? "x" : "s") + f.id;
const hexId = (id, ext) => id.toString(16).toUpperCase().padStart(ext ? 8 : 3, "0");
const fmtInt = (n) => Math.round(n).toLocaleString("en-US");
const bytesOf = (hex) => (hex.match(/../g) || []);
const spacedHex = (hex) => bytesOf(hex).join(" ");

function fmtValue(v) {
  if (typeof v !== "number") return String(v);
  if (Number.isInteger(v)) return v.toLocaleString("en-US");
  const a = Math.abs(v);
  return v.toLocaleString("en-US", { maximumFractionDigits: a >= 100 ? 1 : a >= 1 ? 2 : 4 });
}
function fmtPeriod(s) {
  if (!s) return "Once";
  return s >= 1 ? s.toFixed(2) + NBSP + "s" : Math.round(s * 1000) + NBSP + "ms";
}
function fmtAge(s) {
  if (s < 1) return "now";
  if (s < 60) return Math.floor(s) + NBSP + "s ago";
  return Math.floor(s / 60) + NBSP + "min ago";
}
function unitOf(msg, sig) {
  const m = S.dbcByName.get(msg);
  const s = m && m.signals.find((x) => x.name === sig);
  return s ? s.unit : "";
}
function summary(dec, limit = 4) {
  if (!dec || !dec.s) return dec && dec.err ? esc("Decode error: " + dec.err) : "";
  return Object.entries(dec.s).slice(0, limit)
    .map(([k, v]) => `${esc(k)} <b>${esc(fmtValue(v))}</b>${unitOf(dec.m, k) ? NBSP + esc(unitOf(dec.m, k)) : ""}`)
    .join(", ");
}
function matches(id, ext, name) {
  if (!S.filter) return true;
  const q = S.filter.toLowerCase().replace(/^0x/, "");
  return hexId(id, ext).toLowerCase().includes(q) || (name || "").toLowerCase().includes(q);
}

async function post(path, body) {
  const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json", "X-CAN-UI": "1" }, body: JSON.stringify(body) });
  let data = {};
  try { data = await r.json(); } catch (_) { /* keep empty */ }
  if (!r.ok) throw new Error(data.error || `The server answered ${r.status}.`);
  return data;
}

/* ---- stream ------------------------------------------------------------------------ */
function connect() {
  const es = new EventSource("/api/stream");
  es.onopen = () => { S.online = true; renderNotice(); };
  es.onerror = () => { S.online = false; renderNotice(); };
  es.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.type === "frames") ingest(msg.frames);
    else if (msg.type === "status") setStatus(msg.status);
    else if (msg.type === "event") addEvent(msg.event);
    else if (msg.type === "jobs") { S.jobs = msg.jobs; renderJobs(); }
    else if (msg.type === "snapshot") snapshot(msg);
    else if (msg.type === "dbc") applyDbc(msg);
  };
}

function snapshot(msg) {
  S.ids.clear(); S.order = []; S.trace = []; S.events = [];
  $("#ids-body").textContent = "";
  setDbc(msg.dbc);
  ingest(msg.latest, true);
  ingest(msg.trace, false, true);
  S.events = msg.events.slice().reverse();
  S.jobs = msg.jobs;
  S.loaded = true;
  setStatus(msg.status);
  renderJobs();
  S.dirtyTrace = S.dirtyEvents = true;
  renderAll();
}

/* A DBC was swapped or edited: the server re-decoded what it holds; relabel in place. */
function applyDbc(msg) {
  setDbc(msg.dbc);
  for (const f of msg.latest) {
    const e = S.ids.get(keyOf(f));
    if (!e) continue;
    e.dec = f.dec || null;
    e.dirty = true;
    if (!e.dec && e.open) toggleDetail(e);
  }
  const events = S.trace.filter((r) => r.event && r.t != null);
  S.trace = msg.trace.concat(events).sort((a, b) => a.t - b.t);
  S.dirtyTrace = true;
  const p = S.paused; S.paused = false; renderAll(); S.paused = p;
}

function ingest(frames, latestOnly = false, traceOnly = false) {
  const now = performance.now();
  for (const f of frames) {
    if (!traceOnly && f.dir === "rx") updateId(f, now, latestOnly);
    if (!latestOnly) {
      S.trace.push(f);
      if (S.paused) S.pausedNew++;
    }
  }
  if (S.trace.length > TRACE_MAX) S.trace.splice(0, S.trace.length - TRACE_MAX);
  S.dirtyTrace = true;
}

function updateId(f, now, fromSnapshot) {
  const key = keyOf(f);
  let e = S.ids.get(key);
  if (!e) {
    e = { key, id: f.id, x: !!f.x, d: "", n: 0, t: f.t, period: 0, count: 0, seen: now, changed: new Array(8).fill(0), dec: null, row: null, dirty: true };
    S.ids.set(key, e);
    S.order.push(key);
    S.order.sort((a, b) => { const A = S.ids.get(a), B = S.ids.get(b); return (A.x - B.x) || (A.id - B.id); });
  } else {
    const dt = f.t - e.t;
    if (dt > 0) e.period = e.period ? e.period * 0.8 + dt * 0.2 : dt;
    const prev = bytesOf(e.d), next = bytesOf(f.d);
    for (let i = 0; i < 8; i++) if (prev[i] !== next[i] && !fromSnapshot) e.changed[i] = now;
  }
  e.d = f.d; e.n = f.n; e.t = f.t; e.r = !!f.r; e.dec = f.dec || null;
  e.count += 1; e.seen = now; e.dirty = true;
}

function addEvent(ev) {
  S.events.unshift(ev);
  if (S.events.length > 500) S.events.pop();
  S.dirtyEvents = true;
  S.trace.push({ event: ev, t: ev.t });
  S.dirtyTrace = true;
  renderEventCount();
}

/* ---- status bar + notice ----------------------------------------------------------- */
const STATE_LABEL = { "error-active": ["OK · error active", "ok"], "error-warning": ["Error warning", "bad"], "error-passive": ["Error passive", "bad"], "bus-off": ["Bus-off", "bad"], disconnected: ["Disconnected", "bad"] };

function setStatus(st) {
  S.status = st;
  const chip = $("#bus-state");
  let label = "Unknown", tone = "idle";
  if (st.detecting) { label = "Detecting bit rate"; tone = "idle"; }
  else if (st.waiting) { label = "Waiting for adapter"; tone = "idle"; }
  else if (STATE_LABEL[st.state]) [label, tone] = STATE_LABEL[st.state];
  chip.textContent = label; chip.dataset.tone = tone;

  const src = st.source === "demo" ? "Simulated bus, no hardware" : st.adapter || "PCAN-USB";
  $("#source").textContent = src + (st.listen_only ? ", listen only" : "");
  const off = st.timing && !st.timing.exact ? ` (${(st.timing.error * 100).toFixed(2)}${NBSP}% off)` : "";
  $("#bitrate").textContent = st.detecting
    ? (st.detecting.trying ? "Trying " + fmtShortRate(st.detecting.trying) : "Detecting")
    : fmtInt(st.bitrate) + NBSP + "bit/s" + off;
  $("#bitrate-label").textContent = st.detected ? "Bit rate, detected" : "Bit rate";
  $("#fps").textContent = st.waiting ? "None" : st.fps.toLocaleString("en-US", { maximumFractionDigits: 1 });
  $("#load").textContent = st.waiting ? "None" : (st.load * 100).toFixed(1) + NBSP + "%";
  $("#errs").textContent = st.waiting ? "None" : `rx ${st.rx_err}, tx ${st.tx_err}`;

  const rec = $("#record");
  rec.setAttribute("aria-pressed", st.recording ? "true" : "false");
  rec.textContent = st.recording ? `Recording, ${fmtInt(st.rec_rows)} rows` : "Record";
  rec.title = st.recording ? `Writing logs/${st.recording}. Press to stop.` : "Write every frame and event to a CSV in the logs folder";

  const listen = !!st.listen_only;
  $("#send").disabled = listen; $("#repeat").disabled = listen;
  if (listen) setHelp("Listen-only mode: the adapter does not ACK or send. Turn it off under Bit rate to transmit.");
  renderNotice();
}

function renderNotice() {
  const n = $("#notice");
  const st = S.status;
  let html = "", tone = "";
  if (!S.online && S.loaded) {
    html = "<strong>Lost the connection to the UI server.</strong> Retrying on its own; check that <code>python3 -m canui</code> is still running."; tone = "bad";
  } else if (st && st.waiting) {
    html = "<strong>Waiting for the PCAN-USB.</strong> Plug it in and this screen connects on its own." + (st.error ? " " + esc(st.error) : "");
  } else if (st && st.state === "bus-off") {
    html = "<strong>Bus-off.</strong> The adapter stopped after too many errors and rejoins in 100" + NBSP + "ms. If it repeats, check the bit rate and the 120" + NBSP + "Ω termination."; tone = "bad";
  } else if (st && !st.timing.exact && Math.abs(st.timing.error) > st.timing.tolerance / 2) {
    html = `<strong>Bit rate is ${(st.timing.error * 100).toFixed(2)}${NBSP}% off the requested ${fmtInt(st.requested)}${NBSP}bit/s.</strong> That uses most of the timing tolerance; expect errors unless every node runs a crystal. Open Bit rate for exact rates.`;
  } else if (S.dbc.error) {
    html = `<strong>DBC problem.</strong> ${esc(S.dbc.error)}`; tone = "bad";
  }
  n.hidden = !html;
  n.innerHTML = html;
  if (tone) n.dataset.tone = tone; else delete n.dataset.tone;
}

/* ---- ID table ---------------------------------------------------------------------- */
const CARET = '<svg class="caret" viewBox="0 0 10 10" aria-hidden="true"><path d="M3 1.5 6.5 5 3 8.5"/></svg>';

function buildRow(e) {
  const tr = document.createElement("tr");
  tr.className = "row-main";
  tr.dataset.key = e.key;
  const expandable = !!e.dec;
  tr.innerHTML =
    `<td><button class="expander" type="button" aria-expanded="false"${expandable ? "" : " disabled"} aria-label="Signals of ${hexId(e.id, e.x)}">${CARET}<span class="canid">${hexId(e.id, e.x)}${e.x ? "<small>ext</small>" : ""}</span></button></td>` +
    `<td class="name"></td><td><span class="bytes"></span></td>` +
    `<td class="num period"></td><td class="num count"></td><td class="num age"></td>`;
  const bytes = tr.querySelector(".bytes");
  for (let i = 0; i < 8; i++) { const s = document.createElement("span"); s.className = "byte"; bytes.appendChild(s); }
  const detail = document.createElement("tr");
  detail.className = "detail";
  detail.hidden = true;
  detail.innerHTML = '<td colspan="6"><dl class="readings"></dl></td>';
  tr.querySelector(".expander").addEventListener("click", () => toggleDetail(e));
  e.row = tr; e.detail = detail; e.open = false;
  e.cells = { name: tr.querySelector(".name"), bytes: [...bytes.children], period: tr.querySelector(".period"), count: tr.querySelector(".count"), age: tr.querySelector(".age"), exp: tr.querySelector(".expander") };
  return tr;
}

function toggleDetail(e) {
  e.open = !e.open;
  e.cells.exp.setAttribute("aria-expanded", String(e.open));
  e.row.classList.toggle("is-open", e.open);
  e.detail.hidden = !e.open;
  e.dirty = true;
}

function renderIds() {
  const body = $("#ids-body");
  body.querySelectorAll(".skeleton").forEach((r) => r.remove());
  const now = performance.now();
  let shown = 0, anchor = null;
  for (const key of S.order) {
    const e = S.ids.get(key);
    const name = e.dec ? e.dec.m : "";
    const visible = matches(e.id, e.x, name);
    if (!e.row) {
      const tr = buildRow(e);
      // keep DOM order equal to S.order
      if (anchor) anchor.after(tr, e.detail); else body.prepend(tr, e.detail);
    } else if (anchor && e.row.previousElementSibling !== anchor) {
      anchor.after(e.row, e.detail);
    } else if (!anchor && body.firstElementChild !== e.row) {
      body.prepend(e.row, e.detail);
    }
    anchor = e.detail;
    e.row.hidden = !visible;
    if (!visible) { e.detail.hidden = true; continue; }
    e.detail.hidden = !e.open;
    shown++;

    const age = (now - e.seen) / 1000;
    e.cells.age.textContent = fmtAge(age);
    e.row.classList.toggle("is-stale", age > Math.max(2, e.period * 4));

    const bytes = bytesOf(e.d);
    for (let i = 0; i < 8; i++) {
      const c = e.cells.bytes[i];
      const v = e.r ? (i === 0 ? "RTR" : "") : (i < bytes.length ? bytes[i] : "··");
      if (c.textContent !== v) c.textContent = v;
      c.classList.toggle("byte--gap", !e.r && i >= bytes.length);
      c.classList.toggle("is-changed", now - e.changed[i] < CHANGED_MS);
    }
    if (!e.dirty) continue;
    e.dirty = false;
    e.cells.name.innerHTML = e.dec
      ? `<span class="msgname">${esc(e.dec.m)}</span><span class="summary">${summary(e.dec)}</span>`
      : `<span class="msgname msgname--none">${S.dbc.messages.length ? "Not in DBC" : "No DBC loaded"}</span>`;
    e.cells.exp.disabled = !e.dec;
    e.cells.period.textContent = fmtPeriod(e.period);
    e.cells.count.textContent = fmtInt(e.count);
    if (e.open) renderReadings(e);
  }
  $("#count-ids").textContent = S.ids.size ? fmtInt(S.ids.size) : "";

  const empty = $("#ids-empty");
  const st = S.status;
  const noRows = S.loaded && shown === 0;
  empty.hidden = !noRows;
  if (noRows) {
    if (S.ids.size && S.filter) {
      $("#ids-empty-title").textContent = `Nothing matches “${S.filter}”`;
      $("#ids-empty-body").textContent = "Filter by hex ID (0A0, 18FF50E5) or by a message name from the DBC. Press Escape to clear it.";
    } else if (st && st.detecting) {
      const d = st.detecting;
      $("#ids-empty-title").textContent = "Detecting the bit rate";
      $("#ids-empty-body").textContent = (d.trying ? `Listening at ${fmtInt(d.trying)}${NBSP}bit/s. ` : "") +
        (d.note ? d.note + " " : "") +
        "Each common rate is tried in listen-only mode, so nothing is sent. A node on the bus has to be transmitting.";
    } else if (st && st.waiting) {
      $("#ids-empty-title").textContent = "Waiting for the PCAN-USB";
      $("#ids-empty-body").textContent = "Plug the adapter in. It is opened at " + fmtInt(st.bitrate) + NBSP + "bit/s as soon as your computer sees it.";
    } else {
      $("#ids-empty-title").textContent = "No frames yet";
      $("#ids-empty-body").textContent = st ? `The adapter is listening at ${fmtInt(st.bitrate)}${NBSP}bit/s. Frames show up here the moment a node transmits. Nothing after a few seconds usually means the bit rate does not match.` : "";
    }
  }
}

function renderReadings(e) {
  const dl = e.detail.querySelector(".readings");
  if (!e.dec || !e.dec.s) { dl.innerHTML = `<div class="readings__note">${e.dec && e.dec.err ? esc(e.dec.err) : "No signals decoded."}</div>`; return; }
  dl.innerHTML = Object.entries(e.dec.s).map(([k, v]) => {
    const u = unitOf(e.dec.m, k);
    return `<div class="reading"><dt>${esc(k)}</dt><dd><span class="reading__value">${esc(fmtValue(v))}</span>${u ? `<span class="reading__unit">${esc(u)}</span>` : ""}</dd></div>`;
  }).join("");
}

/* ---- trace ------------------------------------------------------------------------- */
function renderTrace() {
  if (!S.dirtyTrace) return;
  S.dirtyTrace = false;
  const rows = [];
  for (let i = S.trace.length - 1; i >= 0 && rows.length < TRACE_SHOW; i--) {
    const f = S.trace[i];
    if (f.event) {
      if (S.filter) continue;
      rows.push(`<tr class="is-event"><td class="t">${f.t == null ? "" : f.t.toFixed(4)}</td><td></td><td colspan="4">${esc(eventLabel(f.event))}: ${esc(f.event.detail)}</td></tr>`);
      continue;
    }
    const name = f.dec ? f.dec.m : "";
    if (!matches(f.id, f.x, name)) continue;
    const tx = f.dir === "tx";
    rows.push(
      `<tr${tx ? ' class="is-tx"' : ""}><td class="t">${f.t.toFixed(4)}</td>` +
      `<td><span class="dir dir--${f.dir}">${tx ? "Tx" : "Rx"}</span></td>` +
      `<td><span class="canid">${hexId(f.id, f.x)}</span></td>` +
      `<td>${name ? `<span class="msgname">${esc(name)}</span>` : ""}</td>` +
      `<td><span class="bytes">${f.r ? '<span class="byte">RTR</span>' : bytesOf(f.d).map((b) => `<span class="byte">${b}</span>`).join("")}</span></td>` +
      `<td class="decoded">${summary(f.dec, 6)}</td></tr>`);
  }
  $("#trace-body").innerHTML = rows.join("");
  $("#trace-empty").hidden = rows.length > 0 || !S.loaded;
}

/* ---- events ------------------------------------------------------------------------ */
function eventLabel(ev) {
  if (ev.kind === "state") return (STATE_LABEL[ev.state] || [ev.state])[0];
  return { overrun: "Overrun", disconnected: "Adapter lost", reconnected: "Adapter connected", restarted: "Left bus-off", warning: "USB warning", dbc: "DBC loaded", "dbc-error": "DBC problem", detecting: "Detecting bit rate", detected: "Bit rate found", "detect-failed": "Bit rate not found yet" }[ev.kind] || ev.kind;
}
function eventTone(ev) {
  if (ev.kind === "state") return (STATE_LABEL[ev.state] || [0, ""])[1];
  return ["overrun", "disconnected", "warning", "dbc-error", "detect-failed"].includes(ev.kind) ? "bad" : "ok";
}
function renderEventCount() {
  const bad = S.events.filter((e) => eventTone(e) === "bad").length;
  $("#count-events").textContent = bad ? fmtInt(bad) : "";
}
function renderEvents() {
  if (!S.dirtyEvents) return;
  S.dirtyEvents = false;
  $("#events-list").innerHTML = S.events.map((ev) => {
    const d = new Date(ev.wall * 1000);
    const hms = d.toLocaleTimeString("en-GB", { hour12: false });
    const detail = ev.kind === "state" ? `Error counters rx ${ev.rx}, tx ${ev.tx}` : ev.detail;
    return `<li><time datetime="${d.toISOString()}">${hms}</time><span class="ev-kind" data-tone="${eventTone(ev)}">${esc(eventLabel(ev))}</span><span class="ev-detail">${esc(detail)}</span></li>`;
  }).join("");
  $("#events-empty").hidden = S.events.length > 0 || !S.loaded;
  renderEventCount();
}

/* ---- render loop ------------------------------------------------------------------- */
function renderAll() {
  if (S.paused) return;
  if (S.view === "ids") renderIds();
  else if (S.view === "trace") renderTrace();
  else renderEvents();
}
setInterval(renderAll, 100);

/* ---- tabs, filter, pause, clear ---------------------------------------------------- */
const TABS = ["ids", "trace", "events"];
function setView(view, focus) {
  if (!TABS.includes(view)) view = "ids";
  S.view = view;
  for (const v of TABS) {
    const tab = $("#tab-" + v), panel = $("#panel-" + v);
    const on = v === view;
    tab.setAttribute("aria-selected", String(on));
    tab.tabIndex = on ? 0 : -1;
    panel.hidden = !on;
    if (on && focus) tab.focus();
  }
  S.dirtyTrace = S.dirtyEvents = true;
  writeHash();
  const p = S.paused; S.paused = false; renderAll(); S.paused = p;
}
function writeHash() {
  const p = new URLSearchParams();
  if (S.view !== "ids") p.set("view", S.view);
  if (S.filter) p.set("q", S.filter);
  const h = p.toString();
  history.replaceState(null, "", h ? "#" + h : location.pathname);
}
function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  S.filter = p.get("q") || "";
  $("#filter").value = S.filter;
  setView(p.get("view") || "ids");
}

$(".tabs").addEventListener("click", (e) => { const t = e.target.closest(".tab"); if (t) setView(t.id.replace("tab-", "")); });
$(".tabs").addEventListener("keydown", (e) => {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
  e.preventDefault();
  const i = TABS.indexOf(S.view);
  const next = e.key === "Home" ? 0 : e.key === "End" ? TABS.length - 1 : (i + (e.key === "ArrowRight" ? 1 : -1) + TABS.length) % TABS.length;
  setView(TABS[next], true);
});

$("#filter").addEventListener("input", (e) => {
  S.filter = e.target.value.trim();
  S.ids.forEach((x) => (x.dirty = true));
  S.dirtyTrace = true;
  writeHash();
});
$("#filter").addEventListener("keydown", (e) => { if (e.key === "Escape") { e.target.value = ""; e.target.dispatchEvent(new Event("input")); } });
document.addEventListener("keydown", (e) => {
  if (e.key === "/" && !e.target.closest("input, textarea, select, dialog")) { e.preventDefault(); $("#filter").focus(); }
});

$("#pause").addEventListener("click", () => {
  S.paused = !S.paused;
  const b = $("#pause");
  b.setAttribute("aria-pressed", String(S.paused));
  b.textContent = S.paused ? "Resume" : "Pause";
  if (!S.paused) { S.pausedNew = 0; S.dirtyTrace = S.dirtyEvents = true; renderAll(); }
});
setInterval(() => { if (S.paused) $("#pause").textContent = S.pausedNew ? `Resume (${fmtInt(S.pausedNew)} new)` : "Resume"; }, 500);

$("#clear").addEventListener("click", async () => {
  try { await post("/api/clear", {}); } catch (_) { /* local clear still helps */ }
  S.ids.forEach((e) => { e.row && e.row.remove(); e.detail && e.detail.remove(); });
  S.ids.clear(); S.order = []; S.trace = [];
  S.dirtyTrace = true;
  const p = S.paused; S.paused = false; renderAll(); S.paused = p;
});

/* ---- record + mode ----------------------------------------------------------------- */
$("#record").addEventListener("click", async (e) => {
  const b = e.currentTarget;
  b.setAttribute("aria-busy", "true");
  try { await post("/api/record", { on: !(S.status && S.status.recording) }); }
  catch (err) { setHelp(err.message, true); }
  finally { b.removeAttribute("aria-busy"); }
});

function currentMode() {
  const set = document.documentElement.dataset.mode;
  if (set) return set;
  return matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
}
function syncModeButton() { $("#mode").setAttribute("aria-label", currentMode() === "light" ? "Switch to dark mode" : "Switch to light mode"); }
$("#mode").addEventListener("click", () => {
  const next = currentMode() === "light" ? "dark" : "light";
  document.documentElement.dataset.mode = next;
  localStorage.setItem("canui-mode", next);
  syncModeButton();
});
syncModeButton();

/* ---- transmit ---------------------------------------------------------------------- */
function setHelp(text, bad = false, html = false) {
  const h = $("#tx-help");
  if (html) h.innerHTML = text; else h.textContent = text;
  if (bad) h.dataset.tone = "bad"; else delete h.dataset.tone;
}

function setDbc(dbc) {
  S.dbc = dbc || { messages: [], files: [], library: [] };
  S.dbcByName = new Map(S.dbc.messages.map((m) => [m.name, m]));
  const sel = $("#tx-msg");
  const keep = sel.value;
  sel.innerHTML = S.dbc.messages.map((m) => `<option value="${esc(m.name)}">${esc(m.name)} (${hexId(m.id, m.ext)})</option>`).join("");
  if (S.dbcByName.has(keep)) sel.value = keep;
  const has = S.dbc.messages.length > 0;
  $("#mode-dbc").disabled = !has;
  $("label[for=mode-dbc]").title = has ? `From ${S.dbc.files.join(", ")}` : "Load a DBC with the DBC button in the top bar";
  if (!has && $("#mode-dbc").checked) { $("#mode-raw").checked = true; syncTxMode(); }
  // keep typed signal values when the same message survives the swap
  const typed = {};
  document.querySelectorAll("#tx-signals [data-sig]").forEach((el) => { typed[el.dataset.sig] = el.value; });
  buildSignals();
  if (keep === sel.value) document.querySelectorAll("#tx-signals [data-sig]").forEach((el) => { if (el.dataset.sig in typed) el.value = typed[el.dataset.sig]; });

  const files = S.dbc.files || [];
  const btn = $("#open-dbc");
  $("#dbc-label").textContent = files.length === 0 ? "No DBC" : files.length === 1 ? files[0].replace(/\.dbc$/i, "") : `${files.length} DBC files`;
  btn.title = (files.length ? "Decoding with " + files.join(", ") : "No DBC in use") + (S.dbc.error ? ". " + S.dbc.error : "");
  if (S.dbc.error) btn.dataset.tone = "bad"; else delete btn.dataset.tone;
  S.ids.forEach((e) => { e.dirty = true; }); // "Not in DBC" vs "No DBC loaded"
  if (dbcDlg.open) renderDbcList();
  renderNotice();
}

function buildSignals() {
  const m = S.dbcByName.get($("#tx-msg").value);
  const box = $("#tx-signals");
  if (!m) { box.innerHTML = ""; return; }
  box.innerHTML = m.signals.map((s, i) => {
    const id = `sig-${i}`;
    const range = s.min != null && s.max != null ? `${fmtValue(s.min)} to ${fmtValue(s.max)}${s.unit ? NBSP + s.unit : ""}` : s.unit;
    const init = s.initial != null ? s.initial : (s.min != null && s.min > 0 ? s.min : 0);
    if (s.choices) {
      const opts = Object.entries(s.choices).map(([v, n]) => `<option value="${esc(n)}"${Number(v) === init ? " selected" : ""}>${esc(n)} (${esc(v)})</option>`).join("");
      return `<div class="fld"><label for="${id}">${esc(s.name)}</label><select class="field" id="${id}" data-sig="${esc(s.name)}">${opts}</select></div>`;
    }
    return `<div class="fld"><label for="${id}">${esc(s.name)} <span class="range">${esc(range || "")}</span></label>` +
      `<input class="field measured-input" id="${id}" data-sig="${esc(s.name)}" type="number" inputmode="decimal" step="${s.scale || 1}"${s.min != null ? ` min="${s.min}"` : ""}${s.max != null ? ` max="${s.max}"` : ""} value="${init}"></div>`;
  }).join("");
}

function syncTxMode() {
  const dbc = $("#mode-dbc").checked;
  $("#raw-fields").hidden = dbc;
  $("#dbc-fields").hidden = !dbc;
  setHelp("");
}
document.querySelectorAll("input[name=txmode]").forEach((r) => r.addEventListener("change", syncTxMode));
$("#tx-msg").addEventListener("change", buildSignals);

function cleanHex(v) { return v.replace(/0x/gi, "").replace(/[\s,:.-]/g, "").toUpperCase(); }
$("#tx-data").addEventListener("input", (e) => {
  const h = cleanHex(e.target.value);
  const ok = /^[0-9A-F]*$/.test(h) && h.length % 2 === 0 && h.length <= 16;
  $("#tx-bytes").textContent = ok ? `${h.length / 2} byte${h.length === 2 ? "" : "s"}` : "Use pairs of hex digits, up to 8 bytes";
  if (ok) e.target.removeAttribute("aria-invalid");
});
$("#tx-id").addEventListener("input", (e) => {
  const v = cleanHex(e.target.value);
  if (/^[0-9A-F]+$/.test(v) && parseInt(v, 16) > 0x7ff) $("#tx-ext").checked = true;
  e.target.removeAttribute("aria-invalid");
});
$("#tx-rtr").addEventListener("change", (e) => { $("#tx-data").disabled = e.target.checked; });

function readFrame() {
  if ($("#mode-dbc").checked) {
    const signals = {};
    document.querySelectorAll("#tx-signals [data-sig]").forEach((el) => {
      signals[el.dataset.sig] = el.tagName === "SELECT" ? el.value : Number(el.value);
    });
    return { message: $("#tx-msg").value, signals };
  }
  const idEl = $("#tx-id"), dataEl = $("#tx-data");
  const id = cleanHex(idEl.value);
  const data = cleanHex(dataEl.value);
  if (!/^[0-9A-F]{1,8}$/.test(id)) { idEl.setAttribute("aria-invalid", "true"); idEl.focus(); throw new Error("Enter the CAN ID in hex, for example 300 or 18FF50E5."); }
  if (!$("#tx-rtr").checked && (!/^[0-9A-F]*$/.test(data) || data.length % 2 || data.length > 16)) {
    dataEl.setAttribute("aria-invalid", "true"); dataEl.focus(); throw new Error("Data must be up to 8 bytes as hex pairs, for example DE AD BE EF.");
  }
  return { id, ext: $("#tx-ext").checked, rtr: $("#tx-rtr").checked, data: $("#tx-rtr").checked ? "" : data };
}

function sentLine(f) {
  return `Sent <span class="measured">${hexId(f.id, f.x)}</span> <span class="measured">${esc(spacedHex(f.d) || "(no data)")}</span> at <span class="measured">${f.t.toFixed(4)}</span>${NBSP}s.`;
}

$("#tx-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  let frame;
  try { frame = readFrame(); } catch (err) { setHelp(err.message, true); return; }
  const b = $("#send");
  b.setAttribute("aria-busy", "true");
  try {
    const { sent } = await post("/api/send", frame);
    setHelp(sentLine(sent), false, true);
    remember(frame, sent);
  } catch (err) { setHelp(err.message, true); }
  finally { b.removeAttribute("aria-busy"); }
});

$("#repeat").addEventListener("click", async (e) => {
  let frame;
  try { frame = readFrame(); } catch (err) { setHelp(err.message, true); return; }
  const pEl = $("#tx-period");
  const period = Number(pEl.value);
  if (!(period >= 1 && period <= 60000)) { pEl.setAttribute("aria-invalid", "true"); pEl.focus(); setHelp("Period must be between 1 and 60000 ms.", true); return; }
  pEl.removeAttribute("aria-invalid");
  const b = e.currentTarget;
  b.setAttribute("aria-busy", "true");
  try {
    const { jobs } = await post("/api/jobs", { action: "add", period_ms: period, frame });
    S.jobs = jobs; renderJobs();
    setHelp(`Repeating every ${fmtInt(period)}${NBSP}ms. Pause or remove it below.`);
  } catch (err) { setHelp(err.message, true); }
  finally { b.removeAttribute("aria-busy"); }
});

function remember(frame, sent) {
  const sig = JSON.stringify(frame);
  S.recent = S.recent.filter((r) => JSON.stringify(r.frame) !== sig);
  S.recent.unshift({ frame, sent });
  S.recent = S.recent.slice(0, 8);
  renderRecent();
}

function renderRecent() {
  const ul = $("#recent");
  ul.innerHTML = S.recent.map((r, i) => {
    const s = r.sent;
    const name = s.dec ? `<span class="txitem__name">${esc(s.dec.m)}</span>` : "";
    return `<li><div><span class="txitem__id">${hexId(s.id, s.x)}</span>${name}<span class="txitem__data">${esc(spacedHex(s.d) || (s.r ? "Remote frame" : "No data"))}</span></div>` +
      `<div class="txitem__actions"><button class="btn btn--quiet btn--small" type="button" data-again="${i}">Send again</button></div></li>`;
  }).join("");
  $("#recent-empty").hidden = S.recent.length > 0;
}
$("#recent").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-again]");
  if (!b) return;
  const r = S.recent[Number(b.dataset.again)];
  b.setAttribute("aria-busy", "true");
  try { const { sent } = await post("/api/send", r.frame); setHelp(sentLine(sent), false, true); remember(r.frame, sent); }
  catch (err) { setHelp(err.message, true); }
  finally { b.removeAttribute("aria-busy"); }
});

function renderJobs() {
  const ul = $("#jobs");
  ul.innerHTML = S.jobs.map((j) => {
    const name = j.frame.message ? `<span class="txitem__name">${esc(j.frame.message)}</span>` : "";
    return `<li class="${j.running ? "" : "is-paused"}"><div><span class="txitem__id">${hexId(j.id, j.x)}</span>${name}` +
      `<span class="txitem__data">${esc(spacedHex(j.d) || "No data")}</span>` +
      `<span class="txitem__meta">Every <span class="measured">${fmtInt(j.period_ms)}</span>${NBSP}ms, <span class="measured">${fmtInt(j.sent)}</span> sent${j.running ? "" : ", paused"}</span>` +
      (j.error ? `<span class="txitem__err">Stopped: ${esc(j.error)}</span>` : "") + `</div>` +
      `<div class="txitem__actions"><button class="btn btn--quiet btn--small" type="button" data-job="${j.job}" data-act="${j.running ? "pause" : "resume"}">${j.running ? "Pause" : "Resume"}</button>` +
      `<button class="btn btn--quiet btn--small" type="button" data-job="${j.job}" data-act="remove">Remove</button></div></li>`;
  }).join("");
  $("#jobs-empty").hidden = S.jobs.length > 0;
}
$("#jobs").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-job]");
  if (!b) return;
  b.setAttribute("aria-busy", "true");
  try { const { jobs } = await post("/api/jobs", { action: b.dataset.act, job: Number(b.dataset.job) }); S.jobs = jobs; renderJobs(); }
  catch (err) { setHelp(err.message, true); b.removeAttribute("aria-busy"); }
});
/* ---- DBC files --------------------------------------------------------------------- */
const dbcDlg = $("#dbc-dialog");

function fmtWhen(sec) {
  if (!sec) return "";
  const d = new Date(sec * 1000);
  const today = new Date().toDateString() === d.toDateString();
  return today ? "today " + d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

function renderDbcList() {
  const lib = S.dbc.library || [];
  $("#dbc-folder").textContent = S.dbc.folder || "the CAN folder";
  $("#dbc-list").innerHTML = lib.length ? lib.map((f, i) =>
    `<li><label class="check"><input type="checkbox" data-dbc="${esc(f.name)}"${f.active ? " checked" : ""}${f.error && !f.active ? " disabled" : ""} id="dbc-${i}"><span>${esc(f.name)}</span></label>` +
    `<span class="dbclist__meta"><span class="measured">${fmtInt(f.messages)}</span> messages, ${esc(fmtWhen(f.modified))}</span>` +
    (f.error ? `<span class="dbclist__err">${esc(f.error)}</span>` : "") + "</li>").join("")
    : '<li class="dbclist__empty">No .dbc files yet. Load one below.</li>';
}

function dbcHelp(text, tone) {
  const h = $("#dbc-help");
  h.textContent = text;
  if (tone) h.dataset.tone = tone; else delete h.dataset.tone;
}

async function uploadDbc(file) {
  if (!file) return;
  if (!/\.dbc$/i.test(file.name)) { if (!dbcDlg.open) dbcDlg.showModal(); renderDbcList(); dbcHelp(`${file.name} is not a .dbc file.`, "bad"); return; }
  if (!dbcDlg.open) { renderDbcList(); dbcDlg.showModal(); }
  const drop = $("#dbc-drop");
  drop.setAttribute("aria-busy", "true");
  dbcHelp(`Loading ${file.name}…`);
  try {
    const r = await fetch("/api/dbc/upload", { method: "POST", headers: { "Content-Type": "application/octet-stream", "X-CAN-UI": "1", "X-Filename": encodeURIComponent(file.name) }, body: file });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || `The server answered ${r.status}.`);
    setDbc(data.dbc);
    dbcHelp(`${data.note}. ${fmtInt(data.dbc.messages.length)} messages in use.`, "ok");
  } catch (err) {
    dbcHelp(err.message, "bad");
  } finally {
    drop.removeAttribute("aria-busy");
    $("#dbc-file").value = "";
  }
}

$("#open-dbc").addEventListener("click", () => { renderDbcList(); dbcHelp(""); dbcDlg.showModal(); });
$("#dbc-close").addEventListener("click", () => dbcDlg.close());
$("#dbc-file").addEventListener("change", (e) => uploadDbc(e.target.files[0]));
$("#dbc-list").addEventListener("change", async (e) => {
  if (!e.target.matches("[data-dbc]")) return;
  const active = [...document.querySelectorAll("#dbc-list [data-dbc]:checked")].map((c) => c.dataset.dbc);
  try {
    const { dbc } = await post("/api/dbc", { active });
    setDbc(dbc);
    dbcHelp(active.length ? `Decoding with ${active.join(", ")}.` : "No DBC in use: frames show as raw bytes.", "ok");
  } catch (err) { dbcHelp(err.message, "bad"); renderDbcList(); }
});

// drop a .dbc anywhere on the page
const veil = $("#dropveil");
let dragDepth = 0;
const hasFiles = (e) => e.dataTransfer && [...e.dataTransfer.types].includes("Files");
window.addEventListener("dragenter", (e) => { if (!hasFiles(e)) return; e.preventDefault(); dragDepth++; veil.hidden = false; $("#dbc-drop").classList.add("is-over"); });
window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener("dragleave", () => { if (--dragDepth <= 0) { dragDepth = 0; veil.hidden = true; $("#dbc-drop").classList.remove("is-over"); } });
window.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0; veil.hidden = true; $("#dbc-drop").classList.remove("is-over");
  uploadDbc(e.dataTransfer.files[0]);
});

/* ---- settings dialog --------------------------------------------------------------- */
const dlg = $("#settings");
let previewTimer = null;

function setRateChoice(text) {
  const sel = $("#set-rate");
  const preset = [...sel.options].some((o) => o.value === text && o.value !== "custom");
  sel.value = preset ? text : "custom";
  $("#set-bitrate").value = preset ? "" : text;
  syncRateFields();
}
function syncRateFields() {
  const choice = $("#set-rate").value;
  $("#set-custom").hidden = choice !== "custom";
  $("#set-sp").disabled = choice === "auto";
  $("#set-timing-fld").hidden = choice === "auto";
  $("#settings-apply").textContent = choice === "auto" ? "Detect and connect" : "Apply and reconnect";
}

function openSettings() {
  const st = S.status;
  if (st) {
    setRateChoice(st.detecting ? "auto" : st.timing.exact ? fmtShortRate(st.bitrate) : String(Math.round(st.requested)));
    $("#set-listen").checked = !!st.listen_only;
  }
  $("#set-timing").value = "";
  $("#set-sp").value = "auto";
  dlg.showModal();
  preview();
}
function fmtShortRate(r) { return r % 1000000 === 0 ? r / 1000000 + "M" : r % 1000 === 0 ? r / 1000 + "k" : String(Math.round(r)); }

function settingsBody() {
  const choice = $("#set-rate").value;
  const listen_only = $("#set-listen").checked;
  if (choice === "auto") return { bitrate: "auto", listen_only };
  const timing = $("#set-timing").value.trim();
  if (timing) return { timing, listen_only };
  const bitrate = choice === "custom" ? $("#set-bitrate").value.trim() : choice;
  return { bitrate, sample_point: $("#set-sp").value, listen_only };
}

async function preview() {
  const box = $("#set-preview");
  const body = settingsBody();
  if (body.bitrate === "auto") {
    box.dataset.tone = "";
    box.innerHTML = `<span class="preview__line">Listens at 500k, 250k, 1M, 125k, 800k, 100k, 50k, 20k and 10k in turn, in listen-only mode so it never disturbs the bus, and connects at the first rate where valid frames arrive. Usually takes a second or two.</span>` +
      `<span class="preview__line">A node on the bus has to be transmitting. If none is, it keeps listening until one starts.</span>`;
    $("#settings-apply").disabled = false;
    return;
  }
  if (body.bitrate === "") {
    box.dataset.tone = "";
    box.innerHTML = `<span class="preview__line">Type any rate: 83.333k, 33333, 0.5M. Rates the adapter can't hit exactly show the nearest ones it can.</span>`;
    $("#settings-apply").disabled = true;
    return;
  }
  const q = new URLSearchParams(body.timing ? { timing: body.timing } : { bitrate: body.bitrate, sample_point: body.sample_point });
  try {
    const r = await fetch("/api/timing?" + q);
    const t = await r.json();
    if (!r.ok) throw new Error(t.error);
    const off = !t.exact;
    const risky = off && Math.abs(t.error) > t.tolerance / 2;
    box.dataset.tone = risky ? "bad" : "";
    box.innerHTML =
      `<span class="preview__rate">${fmtInt(t.bitrate)}${NBSP}bit/s</span>` +
      `<span class="preview__line">BRP <span class="measured">${t.brp}</span>, TSEG1 <span class="measured">${t.tseg1}</span>, TSEG2 <span class="measured">${t.tseg2}</span>, SJW <span class="measured">${t.sjw}</span>, <span class="measured">${t.tq}</span> tq, sample point <span class="measured">${(t.sample_point * 100).toFixed(1)}${NBSP}%</span>, BTR0BTR1 <span class="measured">${t.btr}</span></span>` +
      `<span class="preview__line">Survives up to <span class="measured">${(t.tolerance * 100).toFixed(2)}${NBSP}%</span> clock mismatch between nodes.</span>` +
      (off ? `<span class="preview__warn">${(t.error * 100).toFixed(2)}${NBSP}% off the requested rate${risky ? ", a large share of that margin" : ""}. Exact rates nearby:</span>` +
        `<span class="preview__picks">${t.nearby.map((r) => `<button class="btn btn--quiet btn--small" type="button" data-rate="${Math.round(r)}">${fmtInt(r)}</button>`).join("")}</span>` : "");
    $("#settings-apply").disabled = false;
  } catch (err) {
    box.dataset.tone = "bad";
    box.innerHTML = `<span class="preview__warn">${esc(err.message || "That timing is not valid.")}</span>`;
    $("#settings-apply").disabled = true;
  }
}
function schedulePreview() { clearTimeout(previewTimer); previewTimer = setTimeout(preview, 200); }
["#set-bitrate", "#set-timing"].forEach((s) => $(s).addEventListener("input", schedulePreview));
$("#set-sp").addEventListener("change", preview);
$("#set-rate").addEventListener("change", () => {
  syncRateFields();
  if ($("#set-rate").value === "custom") $("#set-bitrate").focus();
  preview();
});
$("#set-preview").addEventListener("click", (e) => {
  const b = e.target.closest("[data-rate]");
  if (b) { setRateChoice(fmtShortRate(Number(b.dataset.rate))); $("#set-timing").value = ""; preview(); }
});
$("#settings-cancel").addEventListener("click", () => dlg.close());
$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const b = $("#settings-apply");
  b.setAttribute("aria-busy", "true");
  try {
    await post("/api/config", settingsBody());
    S.ids.forEach((x) => { x.row && x.row.remove(); x.detail && x.detail.remove(); });
    S.ids.clear(); S.order = [];
    dlg.close();
  } catch (err) {
    $("#set-preview").dataset.tone = "bad";
    $("#set-preview").innerHTML = `<span class="preview__warn">${esc(err.message)}</span>`;
  } finally { b.removeAttribute("aria-busy"); }
});
$("#open-settings").addEventListener("click", openSettings);
document.addEventListener("click", (e) => { if (e.target.closest("[data-open-settings]")) openSettings(); });

/* ---- start ------------------------------------------------------------------------- */
readHash();
renderRecent();
renderJobs();
connect();
