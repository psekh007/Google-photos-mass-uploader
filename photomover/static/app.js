/* Photo Mover UI. Plain JS, no build step. All file names are inserted as text (never HTML). */
"use strict";

const $ = (id) => document.getElementById(id);
let STATE = null;
let lastJobFinished = null;

// ------------------------------------------------------------------ helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "checked" || k === "disabled") el[k] = !!v;
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
function hb(n) {
  if (n === null || n === undefined) return "—";
  const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0; n = Number(n);
  while (Math.abs(n) >= 1000 && i < u.length - 1) { n /= 1000; i++; }
  return (i < 2 ? n.toFixed(0) : n.toFixed(1)) + " " + u[i];
}
function hn(n) { return (n === null || n === undefined) ? "—" : Number(n).toLocaleString(); }
function hdur(s) {
  if (s === null || s === undefined || !isFinite(s) || s < 0) return "—";
  s = Math.round(s); if (s < 60) return s + " s";
  const m = Math.floor(s / 60); if (m < 60) return m + " min";
  const hr = Math.floor(m / 60); if (hr < 48) return hr + " h " + (m % 60) + " min";
  return Math.floor(hr / 24) + " d " + (hr % 24) + " h";
}
function toast(msg, ms = 5000) {
  const t = h("div", { class: "toast" }, msg); document.body.append(t);
  setTimeout(() => t.remove(), ms);
}
async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {}, credentials: "same-origin" };
  if (opts.body !== undefined) { init.method = opts.method || "POST"; init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(opts.body); }
  else if (opts.method) init.method = opts.method;
  let r;
  try { r = await fetch(path, init); }
  catch (e) { throw new Error("Can't reach Photo Mover. Is its Terminal window still open?"); }
  let data = null;
  try { data = await r.json(); } catch (e) { /* non-JSON */ }
  if (!r.ok) {
    const msg = (data && (data.detail || data.error)) || ("HTTP " + r.status);
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return data;
}
async function guarded(btn, fn) {
  if (btn) btn.disabled = true;
  try { await fn(); } catch (e) { toast(e.message, 8000); console.error(e); }
  finally { if (btn) btn.disabled = false; }
}
function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); }

// ------------------------------------------------------------------ navigation
document.querySelectorAll("#nav button").forEach((b) => b.addEventListener("click", () => show(b.dataset.screen)));
function show(name) {
  document.querySelectorAll("#nav button").forEach((b) => b.classList.toggle("active", b.dataset.screen === name));
  document.querySelectorAll("section.screen").forEach((s) => s.classList.toggle("active", s.id === "screen-" + name));
  if (name === "report") loadFiles(true);
  if (name === "timeline") loadTimeline();
  if (name === "settings") loadSettings();
  if (name === "help") loadLog();
  if (name === "sources") renderSources();
  location.hash = name;
}

// ------------------------------------------------------------------ live state
let ES = null;
function connect() {
  let es;
  try { es = new EventSource("/api/stream"); ES = es; } catch (e) { poll(); return; }
  es.onmessage = (ev) => {
    let d; try { d = JSON.parse(ev.data); } catch (e) { return; }
    if (d.stream_error) { console.warn(d.stream_error); return; }
    setConn(true); render(d);
  };
  es.onerror = () => { setConn(false); };
}
async function poll() {
  try { render(await api("/api/state")); setConn(true); } catch (e) { setConn(false); }
  setTimeout(poll, 2000);
}
function setConn(ok) {
  $("f-conn").className = ok ? "on" : "warn";
  $("f-conn").textContent = ok ? "Connected" : "Lost connection – is the Terminal window open?";
}

const PILL_CLASS = { "Scanning": "busy", "Analyzing": "busy", "Checking duplicates": "busy", "Finishing scan": "busy",
  "Working": "busy", "Ready": "ok", "Waiting for drive": "warn", "Needs permission": "bad", "Scan incomplete": "warn",
  "Not scanned": "", "Add folders": "" };

function render(d) {
  STATE = d;
  const s = d.summary, job = d.job;
  $("pill").textContent = d.status;
  $("pill").className = "pill " + (PILL_CLASS[d.status] || "");
  $("f-version").textContent = "v" + d.version;

  // banners
  const banners = $("banners"); clear(banners);
  if (d.recovery_message) banners.append(h("div", { class: "banner" }, d.recovery_message));
  for (const src of d.sources) {
    if (!src.connected) banners.append(h("div", { class: "banner info" },
      `Drive "${src.volume_name_at_add}" is not connected. Plug it in — Photo Mover recognizes it automatically.`));
    else if (!src.readable) banners.append(h("div", { class: "banner bad" }, src.message));
  }
  if (job.last && !job.running && job.last.finished_at !== lastJobFinished) {
    if (lastJobFinished !== null) toast(job.last.message, 8000);
    lastJobFinished = job.last.finished_at;
  }
  if (job.last && !job.running && !job.last.ok && job.last.kind === "scan")
    banners.append(h("div", { class: "banner bad" }, job.last.message,
      h("div", { class: "small muted" }, "Open Help & diagnostics → Run checks if this keeps happening.")));
  if (!d.tools.exiftool)
    banners.append(h("div", { class: "banner info" }, "Tip: install exiftool for full RAW/video support — ",
      h("span", { class: "mono" }, "brew install exiftool"), " (see Help & diagnostics)."));

  // source line
  const conn = d.sources.filter((x) => x.connected);
  $("source-line").textContent = d.sources.length
    ? d.sources.map((x) => x.path || `${x.volume_name_at_add}/${x.root_relpath} (not connected)`).join(",  ") + "  →  Google Photos (account set up in Milestone 2)"
    : "No folders added yet. Click “Add folders…” to choose folders on your external drive.";

  // job box
  const p = job.progress;
  if (job.running) {
    const phaseLabel = { scan: "Listing files", analyze: "Reading photo details", hash: "Checking duplicates",
      finalize: "Finishing", selftest: "Running self-test", starting: "Starting" }[p.phase] || p.phase;
    let pct = null;
    if (p.bytes_total) pct = p.bytes_done / p.bytes_total;
    else if (p.total) pct = p.done / p.total;
    $("big").textContent = pct === null ? phaseLabel : Math.floor(pct * 100) + "%";
    const elapsed = p.started_at ? (Date.now() / 1000 - p.started_at) : 0;
    let eta = "";
    if (pct && pct > 0.02 && elapsed > 5) eta = " · about " + hdur(elapsed * (1 - pct) / pct) + " left";
    $("big-sub").textContent = (pct === null ? hn(p.done) + " files so far" :
      phaseLabel + ": " + hn(p.done) + " of " + hn(p.total) + (p.bytes_total ? " (" + hb(p.bytes_done) + " of " + hb(p.bytes_total) + ")" : "")) +
      " · " + hdur(elapsed) + " elapsed" + eta + (job.cancelling ? " · stopping…" : "");
    $("bar").style.width = pct === null ? "100%" : (pct * 100).toFixed(1) + "%";
    $("current").textContent = p.current || "";
  } else {
    $("big").textContent = s.total_files ? hb(s.ready.bytes) + " ready" : "—";
    $("big-sub").textContent = s.total_files
      ? `${hn(s.ready.count)} photos and videos ready to upload, out of ${hn(s.total_files)} files (${hb(s.total_bytes)}) found.` +
        (s.analysis_pending ? ` ${hn(s.analysis_pending)} files still need analysis — click Scan drive to finish.` : "")
      : (d.sources.length ? "Click “Scan drive” to look through your folders." : "Add folders to begin.");
    const done = s.uploaded.bytes, tot = s.uploaded.bytes + s.remaining.bytes;
    $("bar").style.width = tot ? (100 * done / tot).toFixed(1) + "%" : "0%";
    $("current").textContent = "";
  }
  $("btn-scan").classList.toggle("hidden", job.running);
  $("btn-stop").classList.toggle("hidden", !job.running);
  $("btn-scan").disabled = !d.sources.length || !conn.length;
  $("btn-note").textContent = !d.sources.length ? "Add folders first." : (!conn.length ? "Connect the drive to scan." : "");

  // tiles
  $("t-ready").textContent = hn(s.ready.count); $("t-ready-b").textContent = hb(s.ready.bytes);
  $("t-uploaded").textContent = hn(s.uploaded.count); $("t-uploaded-b").textContent = hb(s.uploaded.bytes);
  $("t-dupes").textContent = hn(s.duplicates.count); $("t-dupes-b").textContent = hb(s.duplicates.bytes) + " saved";
  $("t-wont").textContent = hn(s.wont_upload.count); $("t-wont-b").textContent = hb(s.wont_upload.bytes);

  // reason chips
  const chips = $("reason-chips"); clear(chips);
  for (const r of s.by_reason) chips.append(h("span", { class: "chip " + (r.status === "needs_fix" ? "amber" : "red") },
    `${r.label}: ${hn(r.count)}`));
  $("wont-count").textContent = s.wont_upload.count ? `(${hn(s.wont_upload.count)} files, ${hb(s.wont_upload.bytes)})` : "";

  // flags
  const fl = $("flags-list"); clear(fl);
  const fk = Object.entries(s.flags);
  if (!fk.length) fl.append(h("div", { class: "row muted" }, "No notes."));
  for (const [k, v] of fk) fl.append(h("div", { class: "row" }, h("div", { class: "grow" }, v.label),
    h("div", { class: "right" }, hn(v.count)),
    h("button", { class: "b small", onclick: () => { $("cat").value = "flag:" + k; show("report"); } }, "View")));

  // footer
  $("f-awake").className = job.running && d.platform === "darwin" ? "on" : "off";
  $("f-awake").textContent = job.running ? "Mac kept awake" : "Mac sleep normal";
  const allConn = d.sources.length && d.sources.every((x) => x.connected && x.readable);
  $("f-drive").className = !d.sources.length ? "off" : (allConn ? "on" : "warn");
  $("f-drive").textContent = !d.sources.length ? "No drive" : (allConn ? "Drive connected" : "Drive not ready");
  $("f-tools").className = d.tools.exiftool ? "on" : "warn";
  $("f-tools").textContent = d.tools.exiftool ? "exiftool OK" : "exiftool missing";

  if (document.querySelector("#screen-sources.active") && !treeDirty) renderSourcesList();
  refreshWontList();
}

let wontStamp = null;
async function refreshWontList() {
  const stamp = STATE.summary.generated_at;
  if (stamp === wontStamp) return;
  wontStamp = stamp;
  try {
    const d = await api("/api/files?category=wont&limit=5");
    const el = $("wont-list"); clear(el);
    if (!d.files.length) { el.append(h("div", { class: "row muted" }, STATE.summary.total_files ? "Everything found can be uploaded. 🎉" : "Nothing yet — scan a drive first.")); return; }
    for (const f of d.files) el.append(fileRow(f));
    $("btn-see-all").textContent = "See all";
  } catch (e) { /* transient */ }
}
function fileRow(f) {
  return h("div", { class: "row" },
    h("div", { class: "grow" }, h("div", { class: "mono" }, f.path),
      h("span", { class: "chip " + (f.status === "needs_fix" ? "amber" : "red") }, f.reason_label || f.status),
      f.last_error ? h("span", { class: "small muted" }, " " + f.last_error) : null),
    h("div", { class: "right" }, f.size_h));
}

// ------------------------------------------------------------------ overview buttons
$("btn-scan").onclick = (e) => guarded(e.target, async () => { await api("/api/scan", { body: {} }); toast("Scan started. You can keep using the app."); });
$("btn-stop").onclick = (e) => guarded(e.target, async () => { await api("/api/cancel", { body: {} }); toast("Stopping safely… progress is saved."); });
$("btn-add").onclick = () => show("sources");
$("btn-see-all").onclick = () => { $("cat").value = "wont_all"; show("report"); };
$("btn-export").onclick = (e) => guarded(e.target, exportReport);
$("btn-export2").onclick = (e) => guarded(e.target, exportReport);
$("quit").onclick = (e) => guarded(e.target, async () => {
  if (!confirm("Quit Photo Mover? Progress is saved and nothing is lost.")) return;
  if (ES) ES.close();
  await api("/api/shutdown", { body: {} });
  document.body.innerHTML = "<main><h2>Photo Mover has stopped.</h2><p>Your progress is saved. You can close this tab.</p></main>";
});
async function exportReport() {
  const d = await api("/api/report", { body: {} });
  const links = $("export-links"); clear(links);
  links.append(h("a", { href: "/api/download/report/" + encodeURIComponent(d.html_name), target: "_blank" }, "Open HTML report"), "  ·  ",
    h("a", { href: "/api/download/report/" + encodeURIComponent(d.csv_name) }, "Download CSV"));
  toast("Reports saved in " + d.csv.replace(/\/[^/]+$/, ""), 8000);
  if (!document.querySelector("#screen-report.active")) show("report");
}

// ------------------------------------------------------------------ sources
let treeDirty = false, treeSource = null, treeExcl = new Set();
$("btn-pick").onclick = (e) => guarded(e.target, async () => {
  const d = await api("/api/sources/pick", { body: {} });
  if (d.error) toast(d.error, 8000);
  for (const r of d.results) toast(r.message, 8000);
  renderSources();
});
$("btn-add-path").onclick = (e) => guarded(e.target, async () => {
  const path = $("path-input").value.trim(); if (!path) return;
  const r = await api("/api/sources/add", { body: { path } });
  toast(r.message, 8000);
  if (r.ok) $("path-input").value = "";
  renderSources();
});
function renderSources() { renderSourcesList(); }
function renderSourcesList() {
  if (!STATE) return;
  const el = $("source-list"); clear(el);
  if (!STATE.sources.length) { el.append(h("div", { class: "row muted" }, "No folders yet.")); return; }
  for (const s of STATE.sources) {
    const status = !s.connected ? h("span", { class: "chip amber" }, "Drive not connected")
      : (!s.readable ? h("span", { class: "chip red" }, "No permission") : h("span", { class: "chip green" }, "Connected"));
    el.append(h("div", { class: "row" },
      h("div", { class: "grow" },
        h("div", {}, h("b", {}, s.volume_name_at_add), " ", h("span", { class: "mono" }, "/" + s.root_relpath), " ", status),
        h("div", { class: "small muted" }, (s.path || "") + " · " + (s.fs_type || "") + " · last scan: " + (s.last_scan_completed_at || "never") +
          (s.exclusions.length ? " · " + s.exclusions.length + " excluded folder(s)" : "")),
        s.message ? h("div", { class: "small", style: "color:var(--red)" }, s.message) : null),
      h("button", { class: "b", onclick: () => openTree(s) }, "Choose subfolders"),
      h("button", { class: "b danger", onclick: (e) => guarded(e.target, async () => {
        if (!confirm("Remove this folder from Photo Mover's list? (Nothing on the drive or in Google Photos is deleted.)")) return;
        await api(`/api/sources/${s.id}/remove`, { body: {} }); toast("Removed.");
      }) }, "Remove")));
  }
}
async function openTree(s) {
  const d = await api(`/api/sources/${s.id}/tree`);
  treeSource = s; treeExcl = new Set(d.exclusions); treeDirty = false;
  $("tree-title").textContent = s.volume_name_at_add + "/" + s.root_relpath;
  $("tree-box").classList.remove("hidden");
  const root = { name: "(top level)", path: "", kids: new Map(), files: 0, bytes: 0, media: 0, tfiles: 0, tbytes: 0, tmedia: 0 };
  for (const f of d.folders) {
    let node = root;
    if (f.dir) for (const part of f.dir.split("/")) {
      if (!node.kids.has(part)) node.kids.set(part, { name: part, path: node.path ? node.path + "/" + part : part, kids: new Map(), files: 0, bytes: 0, media: 0 });
      node = node.kids.get(part);
    }
    node.files += f.files; node.bytes += f.bytes; node.media += f.media;
  }
  (function total(n) { n.tfiles = n.files; n.tbytes = n.bytes; n.tmedia = n.media;
    for (const k of n.kids.values()) { total(k); n.tfiles += k.tfiles; n.tbytes += k.tbytes; n.tmedia += k.tmedia; } })(root);
  const tree = $("tree"); clear(tree);
  if (!d.folders.length) { tree.append(h("div", { class: "muted" }, "Scan the drive first to see its folders.")); return; }
  tree.append(h("div", { class: "line muted small" }, `Top level: ${hn(root.tfiles)} files, ${hb(root.tbytes)}`));
  for (const k of [...root.kids.values()].sort((a, b) => a.name.localeCompare(b.name))) tree.append(treeNode(k, false));
  $("excl-note").textContent = treeExcl.size ? treeExcl.size + " folder(s) excluded" : "";
}
function treeNode(n, parentExcluded) {
  const excluded = treeExcl.has(n.path);
  const wrap = h("div", { class: "node" + (excluded || parentExcluded ? " excluded" : "") });
  const kidsBox = h("div", { class: "hidden" });
  let rendered = false;
  const tog = h("span", { class: "tog" }, n.kids.size ? "▸" : "");
  tog.onclick = () => {
    if (!n.kids.size) return;
    if (!rendered) { for (const k of [...n.kids.values()].sort((a, b) => a.name.localeCompare(b.name))) kidsBox.append(treeNode(k, excluded || parentExcluded)); rendered = true; }
    kidsBox.classList.toggle("hidden"); tog.textContent = kidsBox.classList.contains("hidden") ? "▸" : "▾";
  };
  const cb = h("input", { type: "checkbox", checked: !excluded && !parentExcluded, disabled: parentExcluded });
  cb.onchange = () => {
    treeDirty = true;
    if (cb.checked) treeExcl.delete(n.path); else treeExcl.add(n.path);
    wrap.classList.toggle("excluded", !cb.checked);
    kidsBox.querySelectorAll("input[type=checkbox]").forEach((c) => { c.disabled = !cb.checked; });
    $("excl-note").textContent = "Unsaved changes · " + treeExcl.size + " folder(s) excluded";
  };
  wrap.append(h("div", { class: "line" }, tog, cb, h("span", { class: "name" }, n.name),
    h("span", { class: "muted small" }, `${hn(n.tmedia)} photos/videos · ${hb(n.tbytes)}`)), kidsBox);
  return wrap;
}
$("btn-save-excl").onclick = (e) => guarded(e.target, async () => {
  if (!treeSource) return;
  // Drop exclusions nested inside another exclusion (redundant).
  const list = [...treeExcl].filter((p) => ![...treeExcl].some((q) => q !== p && p.startsWith(q + "/")));
  await api(`/api/sources/${treeSource.id}/exclusions`, { body: { exclusions: list } });
  treeDirty = false; $("excl-note").textContent = "Saved · " + list.length + " folder(s) excluded";
  toast("Exclusions saved.");
});

// ------------------------------------------------------------------ report
const CATS = [
  ["wont_all", "Won't upload (all reasons)"], ["wont", "Won't upload (photos & videos only)"],
  ["reason:too_big_video", "Videos over 10 GB (fixable)"], ["reason:too_big_photo", "Photos too big"],
  ["reason:too_small", "Too small"], ["reason:unsupported_type", "Unsupported types"],
  ["reason:unreadable", "Unreadable files"], ["reason:zero_bytes", "Empty files"], ["reason:sidecar", "Sidecars (.AAE/.XMP)"],
  ["reason:not_media", "Not photos/videos"], ["duplicate", "Duplicates"],
  ["flag:no_date", "No capture date"], ["flag:date_from_filename", "Date from file name"],
  ["flag:date_from_folder", "Date from folder name"], ["flag:may_fail_type", "TIFF/BMP (may fail)"],
  ["flag:live_photo", "Live Photo pairs"], ["flag:has_sidecar", "Has sidecar"], ["flag:metadata_error", "Couldn't read details"],
  ["flag:changed_since_upload", "Changed after upload"], ["missing", "Missing from drive"],
];
for (const [v, l] of CATS) $("cat").append(h("option", { value: v }, l));
let page = 0; const PAGE = 100;
$("cat").onchange = () => loadFiles(true);
$("prev").onclick = () => { if (page > 0) { page--; loadFiles(false); } };
$("next").onclick = () => { page++; loadFiles(false); };
async function loadFiles(reset) {
  if (reset) page = 0;
  renderReportTotals();
  try {
    const d = await api(`/api/files?category=${encodeURIComponent($("cat").value)}&limit=${PAGE}&offset=${page * PAGE}`);
    const tb = document.querySelector("#file-table tbody"); clear(tb);
    if (!d.files.length) tb.append(h("tr", {}, h("td", { colspan: 4, class: "muted" }, "No files in this category.")));
    for (const f of d.files) {
      const notes = [];
      if (f.reason_label) notes.push(h("span", { class: "chip " + (f.status === "needs_fix" ? "amber" : f.status === "duplicate" ? "" : "red") }, f.reason_label));
      for (const fl of f.flags) notes.push(h("span", { class: "chip" }, (STATE && STATE.flags[fl]) || fl));
      if (f.duplicate_of) notes.push(h("div", { class: "small muted" }, "Same as: " + f.duplicate_of));
      if (f.last_error) notes.push(h("div", { class: "small muted" }, f.last_error));
      const dt = f.capture_date ? f.capture_date.slice(0, 10) + (f.date_source && f.date_source !== "exif" ? " (" + f.date_source + ")" : "") : "";
      tb.append(h("tr", {}, h("td", { class: "mono" }, f.path), h("td", { class: "num" }, f.size_h), h("td", {}, dt), h("td", {}, notes)));
    }
    const from = d.total ? page * PAGE + 1 : 0, to = Math.min(d.total, (page + 1) * PAGE);
    $("page-info").textContent = `${hn(from)}–${hn(to)} of ${hn(d.total)}`;
    $("prev").disabled = page === 0; $("next").disabled = to >= d.total;
    $("cat-info").textContent = "";
  } catch (e) { $("cat-info").textContent = e.message; }
}
function renderReportTotals() {
  if (!STATE) return;
  const s = STATE.summary, el = $("report-totals"); clear(el);
  const t = h("table", { class: "t" }, h("tr", {}, h("th", {}, ""), h("th", { class: "num" }, "Files"), h("th", { class: "num" }, "Size")));
  const rows = [["All files found", s.total_files, s.total_bytes], ["Ready to upload", s.ready.count, s.ready.bytes],
    ["Duplicates (skipped)", s.duplicates.count, s.duplicates.bytes], ["Won't upload / needs fixing", s.wont_upload.count, s.wont_upload.bytes],
    ["In excluded folders", s.excluded.count, s.excluded.bytes]];
  for (const [l, n, b] of rows) t.append(h("tr", {}, h("td", {}, l), h("td", { class: "num" }, hn(n)), h("td", { class: "num" }, hb(b))));
  if (s.missing) t.append(h("tr", {}, h("td", {}, "Missing since last scan"), h("td", { class: "num" }, hn(s.missing)), h("td", {}, "")));
  el.append(t);
}

// ------------------------------------------------------------------ timeline
async function loadTimeline() {
  const el = $("timeline"); clear(el);
  try {
    const d = await api("/api/timeline?limit=300");
    if (!d.events.length) el.append(h("div", { class: "row muted" }, "No events yet."));
    for (const e of d.events) el.append(h("div", { class: "row" },
      h("span", { class: "chip " + (e.level === "error" ? "red" : e.level === "warning" ? "amber" : "") }, e.kind),
      h("div", { class: "grow" }, e.message), h("div", { class: "right small" }, e.ts.replace("T", " ").slice(0, 19))));
  } catch (e) { el.append(h("div", { class: "row" }, e.message)); }
}

// ------------------------------------------------------------------ settings
async function loadSettings() {
  try {
    const d = await api("/api/settings");
    $("set-hash-all").checked = !!d.settings.hash_all_files;
    $("set-mtime").checked = !!d.settings.use_mtime_fallback;
    $("set-mindim").value = d.settings.min_dimension;
  } catch (e) { $("settings-note").textContent = e.message; }
}
$("btn-save-settings").onclick = (e) => guarded(e.target, async () => {
  const d = await api("/api/settings", { body: { hash_all_files: $("set-hash-all").checked,
    use_mtime_fallback: $("set-mtime").checked, min_dimension: Number($("set-mindim").value) } });
  const errs = Object.entries(d.errors || {});
  $("settings-note").textContent = errs.length ? errs.map(([k, v]) => k + ": " + v).join("; ")
    : (d.changed.length ? "Saved." + (d.reclassified ? ` ${hn(d.reclassified)} file decision(s) updated.` : "") : "No changes.");
});

// ------------------------------------------------------------------ help & diagnostics
$("btn-doctor").onclick = (e) => guarded(e.target, async () => {
  const el = $("doctor-list"); clear(el); el.classList.remove("hidden");
  el.append(h("div", { class: "row muted" }, "Checking…"));
  const d = await api("/api/doctor"); clear(el);
  for (const c of d.checks) el.append(h("div", { class: "check " + c.status },
    h("span", { class: "icon" }, c.status === "ok" ? "✓" : c.status === "warn" ? "!" : "✕"),
    h("div", {}, h("b", {}, c.name), " — ", c.detail, c.fix && c.status !== "ok" ? h("div", { class: "small muted" }, "→ " + c.fix) : null)));
});
$("btn-selftest").onclick = (e) => guarded(e.target, async () => {
  await api("/api/selftest", { body: {} });
  $("selftest-status").textContent = " Running…";
  const out = $("selftest-out"); out.classList.remove("hidden"); out.textContent = "Running self-test…";
  for (let i = 0; i < 600; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    const r = await api("/api/selftest/result");
    if (r.available && !(STATE && STATE.job.running && STATE.job.kind === "selftest")) {
      out.textContent = (r.lines || [r.message]).join("\n");
      $("selftest-status").textContent = r.ok ? " ✓ Passed" : " ✕ Failed — create a diagnostics file below and send it.";
      return;
    }
  }
});
$("btn-diag").onclick = (e) => guarded(e.target, async () => {
  const d = await api("/api/diagnostics", { body: {} });
  const el = $("diag-link"); clear(el);
  el.append(" ", h("a", { href: "/api/download/diag/" + encodeURIComponent(d.name) }, "Download " + d.name),
    h("span", { class: "muted" }, "  (also saved at " + d.path + ")"));
});
$("btn-log").onclick = (e) => guarded(e.target, loadLog);
async function loadLog() {
  try { const d = await api("/api/logs?lines=300"); $("log").textContent = d.lines.join("\n"); $("log-file").textContent = d.file;
    $("log").scrollTop = $("log").scrollHeight; } catch (e) { $("log").textContent = e.message; }
}

// ------------------------------------------------------------------ start
window.addEventListener("error", (e) => toast("UI error: " + e.message, 8000));
connect();
api("/api/state").then(render).catch((e) => toast(e.message, 8000));
if (location.hash.length > 1) show(location.hash.slice(1));
