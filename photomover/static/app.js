/* Photo Mover UI. Plain JS, no build step. All file names are inserted as text (never HTML). */
"use strict";

const $ = (id) => document.getElementById(id);
let STATE = null;
let lastJobFinished = null;
let planStamp = null;
let MODE = "simple";
try { if (localStorage.getItem("pm_mode") === "detailed") MODE = "detailed"; } catch (e) { /* private mode */ }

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
  let box = document.getElementById("toasts");
  if (!box) { box = h("div", { id: "toasts" }); document.body.append(box); }
  const t = h("div", { class: "toast", title: "Click to close", onclick: () => t.remove() }, msg); box.append(t);
  while (box.children.length > 4) box.firstChild.remove();
  setTimeout(() => t.remove(), ms);
}
const STALE_TAB = "Photo Mover was restarted, so this tab no longer works. Close it and use the newest Photo Mover tab (or the link in the Terminal window).";
async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {}, credentials: "same-origin" };
  if (opts.body !== undefined) { init.method = opts.method || "POST"; init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(opts.body); }
  else if (opts.method) init.method = opts.method;
  let r;
  try { r = await fetch(path, init); }
  catch (e) { throw new Error(STATE && STATE.background ? "Can't reach Photo Mover. If it was quit, start it again." : "Can't reach Photo Mover. Is its " + winName() + " still open?"); }
  let data = null;
  try { data = await r.json(); } catch (e) { /* non-JSON */ }
  if (r.status === 403) { setConn(false, true); throw new Error(STALE_TAB); }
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
// Parts of the page are rebuilt every second. Replacing a button under the mouse loses a slow
// click, so only swap the new content in when it actually looks different.
function fresh(el) { return document.createElement(el.tagName); }
function swapKids(el, tmp) {
  if (tmp.innerHTML === el.innerHTML) return;
  clear(el); while (tmp.firstChild) el.append(tmp.firstChild);
}

// ------------------------------------------------------------------ navigation
document.querySelectorAll("#nav button").forEach((b) => b.addEventListener("click", () => show(b.dataset.screen)));
function show(name) {
  if (name === "simple" || (name === "overview" && MODE === "simple")) { setMode("simple"); return; }
  if (MODE === "simple") setMode("detailed", name); // any other screen lives in the detailed view
  showScreen(name);
}
function showScreen(name) {
  if (!document.getElementById("screen-" + name)) name = "overview";
  document.querySelectorAll("#nav button").forEach((b) => b.classList.toggle("active", b.dataset.screen === name));
  document.querySelectorAll("section.screen").forEach((s) => s.classList.toggle("active", s.id === "screen-" + name));
  if (name === "report") loadFiles(true);
  if (name === "timeline") { loadTimeline(); loadRuns(); }
  if (name === "settings") loadSettings();
  if (name === "help") loadLog();
  if (name === "sources") renderSources();
  if (name === "setup") loadSetup();
  if (name === "plan") loadPlan();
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
  es.onerror = () => {
    setConn(false);
    // A 403 means the app restarted with a new key: this tab can't recover by itself.
    fetch("/api/state", { credentials: "same-origin" }).then((r) => { if (r.status === 403) { es.close(); setConn(false, true); } }).catch(() => {});
  };
}
async function poll() {
  try { render(await api("/api/state")); setConn(true); } catch (e) { setConn(false); }
  setTimeout(poll, 2000);
}
let staleTab = false;
function setConn(ok, stale) {
  if (stale && !staleTab) { staleTab = true; toast(STALE_TAB, 60000); }
  if (staleTab) ok = false;
  const ca = $("conn-alert");
  ca.classList.toggle("hidden", ok);
  ca.textContent = ok ? "" : (staleTab ? STALE_TAB : lostMsg());
  $("f-conn").className = ok ? "on" : "warn";
  $("f-conn").textContent = ok ? "Connected" : (staleTab ? "Photo Mover was restarted – use the new tab" : "Lost connection – is the Terminal window open?");
}

const PILL_CLASS = { "Scanning": "busy", "Analyzing": "busy", "Checking duplicates": "busy", "Finishing scan": "busy",
  "Working": "busy", "Ready": "ok", "Waiting for drive": "warn", "Needs permission": "bad", "Scan incomplete": "warn",
  "Not scanned": "", "Add folders": "", "Uploading": "busy", "Preparing upload": "busy", "Pausing": "warn",
  "Paused": "warn", "Daily limit": "warn", "Waiting for network": "warn", "Sign in again": "bad",
  "Needs attention": "bad", "Waiting for disk space": "warn", "Stopping": "warn", "Verifying": "busy",
  "Dry run": "busy", "Done": "ok", "Upload finished": "ok", "Google having problems": "warn",
  "Google storage full": "bad" };

function render(d) {
  STATE = d;
  const s = d.summary, job = d.job;
  $("pill").textContent = d.status;
  $("pill").className = "pill " + (PILL_CLASS[d.status] || "");
  $("f-version").textContent = "v" + d.version;

  // banners
  const bannersEl = $("banners"), banners = fresh(bannersEl);
  if (d.recovery_message) banners.append(h("div", { class: "banner" }, d.recovery_message));
  for (const src of d.sources) {
    if (!src.connected) banners.append(h("div", { class: "banner info adv" },
      `Drive "${src.volume_name_at_add}" is not connected. Plug it in — Photo Mover recognizes it automatically.`));
    else if (!src.readable) banners.append(h("div", { class: "banner bad adv" }, src.message));
  }
  if (job.last && !job.running && job.last.finished_at !== lastJobFinished) {
    // The simple view shows the outcome on its main card; the technical one-liner is for the detailed view.
    if (lastJobFinished !== null && (MODE !== "simple" || !job.last.ok)) toast(job.last.message, 8000);
    lastJobFinished = job.last.finished_at;
    if (job.last.kind === "gather") loadFixedCopies();
  }
  if (job.last && !job.running && !job.last.ok && job.last.kind === "scan")
    banners.append(h("div", { class: "banner bad adv" }, job.last.message,
      h("div", { class: "small muted" }, "Open Help & diagnostics → Run checks if this keeps happening.")));
  if (d.account && d.account.email && !d.account.domain_ok)
    banners.append(h("div", { class: "banner bad adv" }, `You're signed in as ${d.account.email}, which is not a @${d.account.expected_domain} account. Sign out and sign in with the right account (Google account screen).`));
  if (d.account && d.account.error && !d.account.signed_in && d.account.client)
    banners.append(h("div", { class: "banner bad adv" }, "Google sign-in: " + d.account.error));
  if (d.upload && d.upload.running && ["daily_limit", "waiting_network", "signed_out", "blocked", "waiting_space", "waiting_drive", "error", "waiting_google", "storage_full"].includes(d.upload.phase))
    banners.append(h("div", { class: "banner adv" + (["signed_out", "blocked", "error", "storage_full"].includes(d.upload.phase) ? " bad" : "") }, d.upload.message || d.status,
      d.upload.phase === "signed_out" ? h("div", {}, h("button", { class: "b small", onclick: () => show("setup") }, "Sign in again")) : null));
  if (d.auto_resume_in !== null && d.auto_resume_in !== undefined)
    banners.append(h("div", { class: "banner info adv" }, "Photo Mover was interrupted while uploading. It continues by itself" +
      (d.auto_resume_in > 0 ? ` in ${d.auto_resume_in} s` : " as soon as it can") + (d.auto_resume_note ? ` (waiting: ${d.auto_resume_note})` : "") + ". ",
      h("button", { class: "b small", onclick: (e) => guarded(e.target, async () => { await api("/api/upload/auto-cancel", { body: {} }); }) }, "Cancel")));
  if (d.pmset_pending && !(d.upload && d.upload.running))
    banners.append(h("div", { class: "banner" }, "The Mac's disk-sleep setting is still changed from the last upload. ",
      h("button", { class: "b small", onclick: (e) => guarded(e.target, restorePmset) }, "Put it back")));
  if (!d.tools.exiftool)
    banners.append(h("div", { class: "banner info tip adv" }, "Tip: exiftool (for full RAW/video support) is not installed yet. ",
      "Quit and start Photo Mover again while online and it installs itself (see Help & diagnostics)."));
  swapKids(bannersEl, banners);

  // source line
  const conn = d.sources.filter((x) => x.connected);
  $("source-line").textContent = d.sources.length
    ? d.sources.map((x) => x.path || `${x.volume_name_at_add}/${x.root_relpath} (not connected)`).join(",  ") + "  →  " + (d.account.email ? "Google Photos (" + d.account.email + ")" : "Google Photos (not signed in)")
    : "No folders added yet. Click “Add folders…” to choose folders on your external drive.";

  // job box
  const p = job.progress;
  if (job.running) {
    const phaseLabel = { scan: "Listing files", analyze: "Reading photo details", hash: "Checking duplicates",
      finalize: "Finishing", selftest: "Running self-test", starting: "Starting",
      gather: "Gathering date-fixed copies into one album" }[p.phase] || p.phase;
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
  } else if (d.upload && d.upload.running || (d.progress && d.progress.uploaded_bytes > 0)) {
    renderUploadBig(d);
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
  renderUploadControls(d);
  $("btn-scan").classList.toggle("hidden", job.running);
  $("btn-stop").classList.toggle("hidden", !job.running);
  $("btn-scan").disabled = !d.sources.length || !conn.length;
  $("btn-note").textContent = !d.sources.length ? "Add folders first." : (!conn.length ? "Connect the drive to scan." : "");

  // tiles
  const pr = d.progress || { remaining_files: s.ready.count, remaining_bytes: s.ready.bytes };
  $("t-ready").textContent = hn(pr.remaining_files); $("t-ready-b").textContent = hb(pr.remaining_bytes);
  $("t-uploaded").textContent = hn(s.uploaded.count); $("t-uploaded-b").textContent = hb(s.uploaded.bytes);
  $("t-dupes").textContent = hn(s.duplicates.count); $("t-dupes-b").textContent = hb(s.duplicates.bytes) + " saved";
  $("t-wont").textContent = hn(s.wont_upload.count); $("t-wont-b").textContent = hb(s.wont_upload.bytes);

  // reason chips
  const chipsEl = $("reason-chips"), chips = fresh(chipsEl);
  for (const r of s.by_reason) chips.append(h("span", { class: "chip " + (r.will_fix ? "green" : r.status === "needs_fix" ? "amber" : "red") },
    `${r.label}: ${hn(r.count)}`));
  swapKids(chipsEl, chips);
  $("wont-count").textContent = s.wont_upload.count ? `(${hn(s.wont_upload.count)} files, ${hb(s.wont_upload.bytes)})` : "";

  // flags
  const flEl = $("flags-list"), fl = fresh(flEl);
  const fk = Object.entries(s.flags);
  if (!fk.length) fl.append(h("div", { class: "row muted" }, "No notes."));
  for (const [k, v] of fk) fl.append(h("div", { class: "row" }, h("div", { class: "grow" }, v.label),
    h("div", { class: "right" }, hn(v.count)),
    h("button", { class: "b small", onclick: () => { $("cat").value = "flag:" + k; show("report"); } }, "View")));
  swapKids(flEl, fl);

  // footer
  $("f-awake").className = job.running && d.platform === "darwin" ? "on" : "off";
  $("f-awake").textContent = job.running ? "Mac kept awake" : "Mac sleep normal";
  const allConn = d.sources.length && d.sources.every((x) => x.connected && x.readable);
  $("f-drive").className = !d.sources.length ? "off" : (allConn ? "on" : "warn");
  $("f-drive").textContent = !d.sources.length ? "No drive" : (allConn ? "Drive connected" : "Drive not ready");
  const up = d.upload;
  if (up && up.running) {
    const mac = d.platform === "darwin";
    $("f-awake").className = up.kept_awake ? "on" : (mac ? "warn" : "off");
    $("f-awake").textContent = up.kept_awake ? "Mac kept awake" : (mac ? "Mac may sleep!" : "Keep-awake not available");
  }
  const netBad = up && up.running && up.phase === "waiting_network";
  $("f-net").className = !up || !up.running ? "off" : (netBad ? "warn" : "on");
  $("f-net").textContent = netBad ? "No internet – waiting" : (up && up.running ? "Internet OK" : "Internet");
  $("account").textContent = d.account.email ? ("Google: " + d.account.email + (d.account.confirmed ? "" : " (not confirmed)")) : "Google: not signed in";
  $("account").className = "account" + (d.account.email && !d.account.domain_ok ? " warntext" : "");
  $("f-tools").className = d.tools.exiftool ? "on" : "warn";
  $("f-tools").textContent = d.tools.exiftool ? "exiftool OK" : "exiftool missing";

  if (MODE === "simple") { try { renderSimple(d); } catch (e) { console.error(e); } }
  if (document.querySelector("#screen-sources.active") && !treeDirty) renderSourcesList();
  if (document.querySelector("#screen-setup.active")) renderSetup(d.account);
  if (job.last && !job.running && job.last.kind === "plan" && job.last.finished_at !== planStamp) { planStamp = job.last.finished_at; if (document.querySelector("#screen-plan.active")) loadPlan(); }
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
  const moving = STATE && STATE.upload && STATE.upload.running;
  const q = moving
    ? "Photos are still moving to Google Photos.\n\nQuit anyway? Moving stops until you start Photo Mover again (it continues where it stopped). To keep it going, press Cancel: you can simply close this window instead."
    : "Quit Photo Mover? Progress is saved and nothing is lost.";
  if (!confirm(q)) return;
  if (ES) ES.close();
  // In the app window: the window itself stops Photo Mover and closes at once.
  if (IN_APP() && window.pywebview.api.quit) {
    document.body.innerHTML = "<main><h2>Photo Mover has stopped.</h2><p>Your progress is saved.</p></main>";
    if (await window.pywebview.api.quit()) return;
  }
  await api("/api/shutdown", { body: {} });
  document.body.innerHTML = "<main><h2>Photo Mover has stopped.</h2><p>Your progress is saved." + (IN_APP() ? "" : " You can close this tab.") + "</p></main>";
  if (IN_APP() && window.pywebview.api.close_window) { try { await window.pywebview.api.close_window(); } catch (err) { /* the window also closes by itself */ } }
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
  const target = $("source-list"), el = fresh(target);
  try { buildSourcesList(el); } finally { swapKids(target, el); }
}
function buildSourcesList(el) {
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
  ["status:failed", "Upload failed"], ["status:done", "Uploaded (not verified yet)"], ["status:verified", "Uploaded and verified"],
  ["flag:date_fixed", "Date written into a copy"], ["flag:fixed_via_derivatives", "Uploaded as pieces / shrunk"],
  ["flag:create_unconfirmed", "Possible duplicate in Google Photos"],
];
for (const [v, l] of CATS) $("cat").append(h("option", { value: v }, l));
let page = 0; const PAGE = 100;
$("cat").onchange = () => loadFiles(true);
$("prev").onclick = () => { if (page > 0) { page--; loadFiles(false); } };
$("next").onclick = () => { page++; loadFiles(false); };
let filesSeq = 0;
async function loadFiles(reset) {
  if (reset) page = 0;
  renderReportTotals();
  const seq = ++filesSeq;
  try {
    const d = await api(`/api/files?category=${encodeURIComponent($("cat").value)}&limit=${PAGE}&offset=${page * PAGE}`);
    if (seq !== filesSeq) return; // a newer request (another category or page) is on its way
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
    ["Duplicates (skipped)", s.duplicates.count, s.duplicates.bytes], ["Videos over 10 GB (will be split into pieces and uploaded)", s.will_fix ? s.will_fix.count : 0, s.will_fix ? s.will_fix.bytes : 0],
    ["Won't upload", s.wont_upload.count, s.wont_upload.bytes],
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
let SETTINGS = {};
async function loadSettings() {
  try {
    const d = await api("/api/settings"); SETTINGS = d.settings;
    document.querySelectorAll("[data-set]").forEach((el) => {
      const v = d.settings[el.dataset.set];
      if (el.type === "checkbox") el.checked = !!v; else el.value = v === null || v === undefined ? "" : v;
    });
    $("settings-note").textContent = "";
  } catch (e) { $("settings-note").textContent = e.message; }
  loadFixedCopies();
}
async function loadFixedCopies() {
  const el = $("fixed-copies"); clear(el);
  try {
    const c = await api("/api/cleanup/fixed");
    if (!c.date_fixed_uploaded) { el.append("No date-fixed copies have been uploaded."); return; }
    el.append(`${hn(c.date_fixed_uploaded)} file(s) were uploaded as date-fixed copies` +
      (c.gathered ? ` (${hn(c.gathered)} already gathered). ` : ". "));
    if (c.to_gather) el.append(h("button", { class: "b small", onclick: (e) => guarded(e.target, async () => {
      await api("/api/cleanup/fixed", { body: {} });
      toast("Gathering them into the album “Photo Mover - date-fixed copies”…", 8000);
    }) }, c.gathered ? "Gather the rest" : "Gather them in one album"));
  } catch (e) { el.append(e.message); }
}
function readSettings() {
  const out = {};
  document.querySelectorAll("[data-set]").forEach((el) => {
    const k = el.dataset.set, def = SETTINGS[k];
    let v = el.type === "checkbox" ? el.checked : el.value;
    if (typeof def === "number") v = Number(v);
    if (v !== def) out[k] = v;
  });
  return out;
}
$("btn-save-settings").onclick = (e) => guarded(e.target, async () => {
  const body = readSettings();
  if (!Object.keys(body).length) { $("settings-note").textContent = "No changes."; return; }
  const d = await api("/api/settings", { body });
  const errs = Object.entries(d.errors || {});
  await loadSettings();
  $("settings-note").textContent = errs.length ? "Not saved: " + errs.map(([k, v]) => k + " " + v).join("; ")
    : (d.changed.length ? "Saved." + (d.reclassified ? ` ${hn(d.reclassified)} file decision(s) updated.` : "") : "No changes.");
  $("settings-note").className = "small " + (errs.length ? "errtext" : "muted");
});
$("btn-notify-test").onclick = (e) => guarded(e.target, async () => {
  const d = await api("/api/notify/test", { body: {} });
  const parts = [];
  parts.push(d.mac ? "Mac notification sent" : "Mac notifications are off");
  if (d.ntfy) parts.push("phone: " + d.ntfy); else parts.push("no phone topic set");
  toast(parts.join(" · ") + ". (Save settings first if you just changed them.)", 9000);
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


// ------------------------------------------------------------------ upload (overview)
// The overall estimate (server: uploader.time_left): the slowest of connection speed, Google's pace
// for large videos and Google's daily request limit decides.
function roughDur(s) {
  if (s < 3600) return Math.max(1, Math.round(s / 60)) + " min";
  if (s < 36 * 3600) { const hr = Math.round(s / 3600); return hr + (hr === 1 ? " hour" : " hours"); }
  const dd = Math.round(s / 86400); return dd + (dd === 1 ? " day" : " days");
}
function leftText(t) {
  if (!t || !(t.seconds > 0)) return "";
  const f = new Date(t.finish_at * 1000);
  const when = t.seconds > 20 * 3600 ? f.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" })
    : f.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  let out = `About ${roughDur(t.seconds)} left (finishing around ${when})`;
  if (t.by === "pace") out += `; Google lets in only about ${Math.max(1, Math.round(t.rate_gb_per_hour * 24))} GB of very large videos a day (a limit on Google's side), and that sets the pace`;
  else if (t.by === "quota") out += "; Google's daily limit on requests sets the pace, and Photo Mover continues by itself each day";
  out += ".";
  if (t.google_pause) out += " Add however long Google's current pause lasts.";
  return out;
}
// A video over 10 GB being split into pieces ahead of its turn (while other files upload).
function prepText(up) {
  const out = [];
  const p = up && up.preparing;
  if (p) out.push(`Preparing big video ${p.video} of ${p.videos} (piece ${p.piece} of ${p.pieces}) so it is ready when its turn comes.`);
  const L = up && up.phase === "waiting_google" && up.limit;
  if (L) {
    const now = L.now || Date.now() / 1000, next = Math.max(0, L.next_try - now);
    out.push(`Still working: waiting for Google ${hdur(now - L.since)} so far, checked ${hn(L.tries)} time${L.tries === 1 ? "" : "s"}, ` +
      (next > 1 ? `next check in ${hdur(next)}.` : "checking now."));
  }
  const q = up && up.pacing;
  if (q) out.push(`${hb(q.waiting_bytes)} of large videos are uploaded and waiting for Google to add them.`);
  return out.join(" ");
}
const STAGE = { preparing: "preparing", fixing_date: "writing date", splitting: "making piece", reading: "uploading",
  uploading: "uploading", finalizing: "finishing", waiting: "waiting" };
function renderUploadBig(d) {
  const p = d.progress, up = d.upload;
  if (!p) return;
  $("big").textContent = (p.percent || 0).toFixed(1) + "%";
  let sub = `${hb(p.uploaded_bytes)} of ${hb(p.total_bytes)} uploaded · ${hn(p.uploaded_files)} files done · ${hn(p.remaining_files)} to go`;
  if (up && up.running) {
    if (up.speed_bps > 0) sub += ` · ${hb(up.speed_bps)}/s`;
  }
  const lt = leftText(d.time_left);
  if (lt && up && up.running) sub += " · " + lt.replace(/\.$/, "");
  $("big-sub").textContent = sub;
  $("bar").style.width = (p.percent || 0).toFixed(2) + "%";
  $("current").textContent = "";
}
function renderUploadControls(d) {
  const up = d.upload, running = !!(up && up.running), paused = running && ["paused", "pausing"].includes(up.phase);
  const busy = d.job.running;
  $("btn-upload").classList.toggle("hidden", running);
  const scanJoin = busy && d.job.kind === "scan" && d.upload_during_scan;  // upload while scanning
  $("btn-upload").disabled = (busy && !scanJoin) || !(d.account.signed_in && d.account.confirmed);
  $("btn-upload").title = !d.account.signed_in ? "Sign in on the Google account screen first" : (!d.account.confirmed ? "Confirm the account first" : "");
  const nothingLeft = d.progress && d.progress.done;
  $("btn-upload").textContent = nothingLeft ? "Nothing left to upload" : (d.progress && d.progress.uploaded_files ? "Continue upload" : "Start upload");
  if (nothingLeft && !scanJoin) $("btn-upload").disabled = true;
  if (scanJoin) $("btn-upload").textContent = "Start upload now (while scanning)";
  $("btn-pause").classList.toggle("hidden", !running || paused);
  $("btn-resume").classList.toggle("hidden", !paused);
  $("btn-upstop").classList.toggle("hidden", !running);
  $("speed-sel").classList.toggle("hidden", !running);
  $("btn-verify").classList.toggle("hidden", running);
  $("btn-verify").disabled = busy || !d.account.confirmed || !(d.verify && (d.verify.done_unverified || d.verify.verified));
  if (running && document.activeElement !== $("speed-sel")) {
    const lim = up.limit_bps ? String(Math.round(up.limit_bps / 1e6)) : "0";
    if ([...$("speed-sel").options].some((o) => o.value === lim)) $("speed-sel").value = lim;
  }
  // upload box
  const box = $("upload-box"); box.classList.toggle("hidden", !running);
  if (running) {
    let msg = up.message || "";
    if (up.phase === "daily_limit" && up.resume_at) msg += " Resumes about " + new Date(up.resume_at).toLocaleString() + ".";
    $("up-msg").textContent = [msg, `${up.concurrency} at once` + (up.auto ? " (auto)" : ""),
      up.pending_creates ? `${hn(up.pending_creates)} waiting to be added to albums` : "", prepText(up)].filter(Boolean).join(" · ");
    const el = $("inflight"); clear(el);
    if (!up.inflight.length) el.append(h("div", { class: "row muted small" }, paused ? "Paused." : "Waiting for the next file…"));
    for (const f of up.inflight.slice(0, 8)) {
      const pct = f.size ? Math.min(100, 100 * f.sent / f.size) : 0;
      el.append(h("div", { class: "row" }, h("div", { class: "grow" }, h("div", { class: "mono" }, f.path || f.name),
        h("div", { class: "bar mini" }, h("div", { style: "width:" + pct.toFixed(1) + "%" }))),
        h("div", { class: "right small" }, (STAGE[f.stage] || f.stage || "") + " · " + hb(f.sent) + " / " + hb(f.size))));
    }
    const q = up.quota;
    $("up-quota").textContent = q ? `Google requests today: ${hn(q.used)} of ${hn(q.limit)} (resets ${new Date(q.resets_at).toLocaleString()})` : "";
  }
  // verify banner
  const vb = $("verify-banner"), v = d.verify;
  vb.classList.toggle("hidden", running || !v || v.state === "empty");
  if (!running && v && v.state !== "empty") {
    vb.className = "banner " + (v.state === "green" ? "good" : v.state === "red" ? "bad" : "info");
    const vbEl = vb, vbNew = fresh(vb);
    vbNew.append(h("b", {}, v.state === "green" ? "✓ " : v.state === "red" ? "✕ " : "• "), v.message);
    if (v.failed) {
      const reasons = Object.entries(v.failed_by_reason || {}).map(([k, n]) => `${(d.reasons[k] && d.reasons[k].label) || k}: ${hn(n)}`).join(" · ");
      vbNew.append(h("div", { class: "small" }, reasons),
        h("div", { class: "btns" }, h("button", { class: "b", onclick: (e) => guarded(e.target, retryFailed) }, "Retry these"),
          h("button", { class: "b", onclick: () => { $("cat").value = "status:failed"; show("report"); } }, "See the list")));
    }
    swapKids(vbEl, vbNew);
  }
}
async function startUpload() {
  const a = STATE && STATE.account;
  if (!a || !a.confirmed) { toast("Sign in and confirm the Google account first.", 8000); show("setup"); return; }
  const r = await api("/api/upload/start", { body: {} });
  toast(r.note || ("Uploading to " + a.email + ". You can close this " + (IN_APP() ? "window" : "tab") + "; the upload keeps going. Only Quit stops it."), 9000);
  show("overview");
}
$("btn-upload").onclick = (e) => guarded(e.target, startUpload);
$("btn-pause").onclick = (e) => guarded(e.target, async () => { await api("/api/upload/pause", { body: {} }); toast("Pausing: files in progress finish their current piece first."); });
$("btn-resume").onclick = (e) => guarded(e.target, async () => { await api("/api/upload/resume", { body: {} }); });
$("btn-upstop").onclick = (e) => guarded(e.target, async () => {
  if (!confirm("Stop the upload? Everything uploaded so far is kept, and Continue picks up where it stopped.")) return;
  toast("Stopping safely… this can take up to a minute.", 8000);
  await api("/api/upload/stop", { body: {} });
});
$("speed-sel").onchange = (e) => guarded(null, async () => {
  const d = await api("/api/upload/speed", { body: { bandwidth_limit_mbps: Number(e.target.value) } });
  toast(Number(e.target.value) ? "Speed limited to " + e.target.value + " MB/s (night full-speed setting still applies)." : "Full speed.");
  if (d.errors && Object.keys(d.errors).length) toast(JSON.stringify(d.errors), 8000);
});
$("btn-verify").onclick = (e) => guarded(e.target, async () => {
  await api("/api/verify", { body: {} });
  toast("Checking every uploaded item with Google Photos… (uses about 1 Google request per 50 files)", 8000);
});
async function retryFailed() {
  const r = await api("/api/retry", { body: {} });
  toast(hn(r.queued) + " file(s) will be tried again. Click Continue upload.", 8000);
}
async function restorePmset() {
  const r = await api("/api/pmset/restore", { body: {} });
  toast(r.ok ? "Disk-sleep setting restored." : "Couldn't restore: " + r.error, 9000);
}
$("btn-fixvid").onclick = async () => {
  $("fixvid-box").classList.toggle("hidden");
  try { const d = await api("/api/settings"); document.querySelectorAll("input[name=fixvid]").forEach((r) => { r.checked = r.value === d.settings.big_video_action; }); } catch (e) { /* ignore */ }
};
$("btn-fixvid-save").onclick = (e) => guarded(e.target, async () => {
  const sel = document.querySelector("input[name=fixvid]:checked"); if (!sel) return;
  const d = await api("/api/fix/videos", { body: { action: sel.value } });
  const t = d.tools || {};
  let note = sel.value === "skip" ? "Big videos will be skipped." : `${hn(d.videos)} video(s) will be ${sel.value === "split" ? "split" : "shrunk"} during the upload.`;
  if (sel.value !== "skip" && t.ffmpeg === false) note += " ffmpeg is missing — quit and start Photo Mover again while online; it installs ffmpeg by itself.";
  $("fixvid-note").textContent = note;
});

// ------------------------------------------------------------------ Google account (setup)
async function loadSetup() {
  try { renderSetup(await api("/api/auth")); } catch (e) { toast(e.message, 8000); }
}
function statusRow(ok, title, detail) {
  return h("div", { class: "check " + (ok === true ? "ok" : ok === false ? "fail" : "warn") },
    h("span", { class: "icon" }, ok === true ? "✓" : ok === false ? "✕" : "!"), h("div", {}, h("b", {}, title), detail ? h("div", { class: "small muted" }, detail) : null));
}
let lastSetupKey = null;
function renderSetup(a) {
  if (!a) return;
  const key = JSON.stringify(a); if (key === lastSetupKey) return; lastSetupKey = key;
  const cs = $("client-status"); clear(cs);
  cs.append(a.client ? statusRow(true, "Client file installed", "Client " + (a.client_hint || ""))
    : statusRow(false, "No client file yet", a.client_error || "Choose the JSON file you downloaded from Google Cloud."));
  const ss = $("signin-status"); clear(ss);
  if (a.signed_in) {
    ss.append(statusRow(a.domain_ok ? true : null, "Signed in as " + a.email, a.domain_ok ? "Sign-in is saved in the Mac's Keychain." :
      `This is not a @${a.expected_domain} account. Sign out and use the right one.`));
    if (a.missing_scopes.length) ss.append(statusRow(false, "Missing permissions", "Sign in again and tick every box Google shows."));
    if (!a.drive_scope) ss.append(statusRow(null, "Storage check not allowed", "Optional: allows Photo Mover to check free Google storage."));
  } else ss.append(statusRow(false, "Not signed in", a.error || (a.client ? "Click Sign in with Google." : "Install the client file first.")));
  ss.append(h("div", { class: "row small muted" }, "Keychain: " + (a.keychain || "unknown")));
  $("btn-signin").disabled = !a.client;
  $("btn-signin").textContent = a.signed_in ? "Sign in again…" : "Sign in with Google…";
  $("btn-signout").classList.toggle("hidden", !a.signed_in);
  $("confirm-label").classList.toggle("hidden", !a.signed_in || a.confirmed);
  $("confirm-email").textContent = a.email || "";
  $("btn-confirm").classList.toggle("hidden", !a.signed_in || a.confirmed);
  $("btn-confirm").disabled = !$("confirm-check").checked;
  $("confirm-text").textContent = !a.signed_in ? "Sign in first." : a.confirmed
    ? "✓ Confirmed: photos will be uploaded to " + a.email + "."
    : "Photos will be uploaded to the Google Photos of the account below. Check it is the right one — this can't be undone later without deleting photos by hand.";
}
$("confirm-check").onchange = () => { $("btn-confirm").disabled = !$("confirm-check").checked; };
$("btn-client-save").onclick = (e) => guarded(e.target, async () => {
  const f = $("client-file").files[0]; if (!f) { toast("Choose the file first."); return; }
  const text = await f.text();
  await api("/api/auth/client", { body: { json: text } });
  toast("Client file saved. Now sign in."); lastSetupKey = null; loadSetup();
});
let signinPoll = null;
$("btn-signin").onclick = (e) => guarded(e.target, async () => {
  const r = await api("/api/auth/start", { body: {} });
  const w = window.open(r.url, "_blank");
  if (!w) { $("signin-note").textContent = ""; $("signin-note").append("Pop-up blocked: ", h("a", { href: r.url, target: "_blank" }, "open the Google sign-in page")); }
  else $("signin-note").textContent = "Finish signing in in the new tab, then come back here.";
  clearInterval(signinPoll);
  let n = 0;
  signinPoll = setInterval(async () => {
    n++; if (n > 200) clearInterval(signinPoll);
    try { const a = await api("/api/auth"); renderSetup(a); if (a.signed_in && a.email) { clearInterval(signinPoll); $("signin-note").textContent = ""; } } catch (err) { /* keep waiting */ }
  }, 3000);
});
$("btn-signout").onclick = (e) => guarded(e.target, async () => {
  if (!confirm("Sign out of Google? Upload progress is kept. You'll need to sign in again to continue.")) return;
  await api("/api/auth/signout", { body: {} }); lastSetupKey = null; loadSetup();
});
$("btn-confirm").onclick = (e) => guarded(e.target, async () => {
  const email = $("confirm-email").textContent;
  await api("/api/auth/confirm", { body: { email } });
  toast("Confirmed. Next: Plan & checklist."); lastSetupKey = null; loadSetup();
});
$("btn-conntest").onclick = (e) => guarded(e.target, async () => {
  const el = $("conntest"); clear(el); el.classList.remove("hidden"); el.append(h("div", { class: "row muted" }, "Testing…"));
  const r = await api("/api/auth/test", { body: {} }); clear(el);
  for (const s of r.steps) el.append(statusRow(s.ok, s.name, s.detail));
});

// ------------------------------------------------------------------ plan & checklist
async function loadPlan() {
  try {
    const [p, al] = await Promise.all([api("/api/plan"), api("/api/albums?limit=500")]);
    renderPlan(p.plan); renderAlbums(al.albums);
  } catch (e) { toast(e.message, 8000); }
  loadChecklist();
  try { const s = await api("/api/settings"); $("set-pmset-quick").checked = !!s.settings.pmset_disksleep; } catch (e) { /* ignore */ }
  $("btn-pmset-restore").classList.toggle("hidden", !(STATE && STATE.pmset_pending));
}
function renderPlan(p) {
  const el = $("plan-out"); clear(el);
  if (!p) { el.append("No dry run yet."); return; }
  const e = p.estimate, st = p.storage || {}, sp = p.speed;
  const t = h("table", { class: "t" });
  const row = (l, v, cls) => t.append(h("tr", {}, h("td", {}, l), h("td", { class: cls || "" }, v)));
  row("To upload", `${hn(e.files)} files (${hn(e.items)} items in Google Photos), ${hb(e.bytes)}`);
  row("Albums", p.albums.mode === "flat" ? "No albums (setting)" : `${hn(p.albums.count)} albums` + (p.albums.split.length ? ` · ${p.albums.split.length} folder(s) too big for one album, split into parts` : ""));
  row("Google requests", `${hn(e.requests.total)} in total (uploads ${hn(e.requests.uploads)}, album adds ${hn(e.requests.batch_create)}, new albums ${hn(e.requests.albums)}, verify ${hn(e.requests.verify)})`);
  row("Daily limit", `${hn(e.requests.daily_limit)} requests per day → ${e.quota_days <= 1 ? "fits in one day" : "about " + Math.ceil(e.quota_days) + " days"} of Google's limit`);
  row("Upload speed", sp && sp.bytes_per_s ? `${hb(sp.bytes_per_s)}/s (tested ${new Date(sp.at).toLocaleString()})` : (p.speed_error ? "Speed test failed: " + p.speed_error : "Not tested"));
  row("Estimated time", e.estimated_seconds !== null && e.estimated_seconds !== undefined ? (e.estimated_seconds < 60 ? "under a minute" : "about " + hdur(e.estimated_seconds)) + (e.quota_days > 1 ? " (limited by Google's daily request limit; it continues automatically each day)" : "") + (e.big_video_seconds > 3600 && e.big_video_seconds >= (e.estimated_seconds || 0) * 0.9 ? ` (${hb(e.big_video_bytes)} of very large videos: Google lets these in only slowly, so they set the pace)` : "") : "Unknown until the speed test runs");
  row("Google storage", st.message || "—", st.state === "short" ? "errtext" : st.state === "tight" ? "warntext" : "");
  el.append(t, h("div", { class: "small muted" }, "Dry run from " + new Date(p.generated_at).toLocaleString()));
}
function renderAlbums(list) {
  const el = $("album-list"); clear(el);
  $("album-count").textContent = list.length ? `(${hn(list.length)}${list.length >= 500 ? "+" : ""})` : "";
  if (!list.length) { el.append(h("div", { class: "row muted" }, "No albums planned yet. Run a dry run.")); return; }
  for (const a of list) el.append(h("div", { class: "row" }, h("div", { class: "grow" }, a.title),
    h("div", { class: "right small" }, `${hn(a.uploaded)} / ${hn(a.planned_count)}` + (a.created ? " · created" : ""))));
}
async function loadChecklist() {
  const el = $("checklist"); clear(el); el.append(h("div", { class: "row muted" }, "Checking…"));
  try {
    const d = await api("/api/checklist"); clear(el);
    for (const i of d.items) el.append(statusRow(i.state === "ok" ? true : i.state === "fail" ? false : null, i.label, i.detail));
  } catch (e) { clear(el); el.append(h("div", { class: "row" }, e.message)); }
}
$("btn-plan").onclick = (e) => guarded(e.target, async () => {
  await api("/api/plan", { body: { speed_test: $("plan-speed").checked } });
  toast("Dry run started (about 10–60 seconds)."); $("plan-out").textContent = "Working…";
});
$("btn-checklist").onclick = (e) => guarded(e.target, loadChecklist);
$("set-pmset-quick").onchange = (e) => guarded(null, async () => {
  const d = await api("/api/settings", { body: { pmset_disksleep: e.target.checked } });
  if (d.errors && d.errors.pmset_disksleep) toast(d.errors.pmset_disksleep, 8000);
});
$("btn-upload2").onclick = (e) => guarded(e.target, startUpload);
$("btn-pmset-restore").onclick = (e) => guarded(e.target, restorePmset);

// ------------------------------------------------------------------ run history
async function loadRuns() {
  const tb = document.querySelector("#runs tbody"); clear(tb);
  try {
    const d = await api("/api/runs?limit=50");
    if (!d.runs.length) tb.append(h("tr", {}, h("td", { colspan: 5, class: "muted" }, "No runs yet.")));
    const MODE = { upload: "Upload", dry_run: "Dry run", verify: "Verify" };
    for (const r of d.runs) tb.append(h("tr", {}, h("td", {}, (r.started_at || "").replace("T", " ").slice(0, 16)),
      h("td", {}, MODE[r.mode] || r.mode || ""), h("td", {}, (r.stop_reason || (r.ended_at ? "" : "running")) + (r.summary ? " — " + r.summary : "")),
      h("td", { class: "num" }, r.mode === "upload" ? hn(r.files_done) + (r.files_failed ? ` (${hn(r.files_failed)} failed)` : "") : ""),
      h("td", { class: "num" }, r.mode === "upload" ? hb(r.bytes_uploaded) : "")));
  } catch (e) { tb.append(h("tr", {}, h("td", { colspan: 5 }, e.message))); }
}


// ------------------------------------------------------------------ simple view
// One friendly screen: what is happening, and the one thing to do next. Everything else lives in the
// detailed view. Buttons carry an action name (data-act) and read STATE when clicked, so a button that
// survives a re-render never acts on old data.
function setMode(mode, screen) {
  MODE = mode === "detailed" ? "detailed" : "simple";
  try { localStorage.setItem("pm_mode", MODE); } catch (e) { /* ignore */ }
  document.body.classList.toggle("simple", MODE === "simple");
  $("mode-toggle").textContent = MODE === "simple" ? "Detailed view" : "Simple view";
  if (MODE === "simple") {
    document.querySelectorAll("section.screen").forEach((s) => s.classList.toggle("active", s.id === "screen-simple"));
    history.replaceState(null, "", location.pathname + location.search);
    if (STATE) renderSimple(STATE);
  } else if (screen) showScreen(screen === "simple" ? "overview" : screen);
}
$("mode-toggle").onclick = () => setMode(MODE === "simple" ? "detailed" : "simple", "overview");

const RING_C = 2 * Math.PI * 88;
function setRing(pct, opts) {
  const o = opts || {};
  const ring = $("s-ring");
  ring.className = "s-ring" + (o.done ? " done" : "") + (o.busy ? " busy" : "");
  const p = pct === null || pct === undefined ? 0 : Math.max(0, Math.min(1, pct));
  $("s-ring-fg").style.strokeDashoffset = String(RING_C * (1 - p));
  $("s-icon").className = "s-icon " + (o.icon || "");
  $("s-icon").textContent = o.icon ? " " : "";
  $("s-pct").textContent = o.icon ? "" : (pct === null || pct === undefined ? "" : (p >= 0.9995 ? "100" : Math.floor(p * 1000) / 10) + "%");
  $("s-pct-sub").textContent = o.sub || "";
}

function winName() { return STATE && STATE.platform !== "darwin" ? "Photo Mover (Ubuntu) window" : "Terminal window"; }
function lostMsg() {
  return STATE && STATE.background ? "Lost contact with Photo Mover. If it was quit, start it again. (This page reconnects by itself.)"
    : "Lost contact with Photo Mover. Is its " + winName() + " still open? (This page reconnects by itself.)";
}
function simpleModel(d) {
  const a = d.account || {}, s = d.summary, job = d.job, up = d.upload, pr = d.progress, v = d.verify;
  const running = !!(up && up.running);
  const m = { step: 1, title: "", msg: "", acts: [], hint: "", ring: null, ringOpts: {} };
  const src = d.sources || [];
  const scanned = src.length && src.every((x) => x.last_scan_completed_at) && s.total_files > 0 && !s.analysis_pending;

  // Things already running come first: they must never be hidden behind a setup step.
  if (running) {
    m.step = 3;
    const ph = up.phase;
    m.ring = pr ? pr.percent / 100 : 0;
    m.ringOpts = { busy: ph === "uploading" || ph === "preparing" || ph === "retrying", sub: "of the data" };
    const paused = ph === "paused" || ph === "pausing";
    m.title = paused ? "Paused" : ({ preparing: "Getting ready…", stopping: "Stopping safely…",
      daily_limit: "Taking a break (Google\u2019s daily limit)", waiting_network: "Waiting for the internet",
      waiting_drive: "Waiting for the drive", waiting_space: "This Mac's disk is full",
      waiting_google: "Google is busy — waiting", pacing: "Adding the large videos…", waiting_scan: "Waiting for the scan to find more", storage_full: "Google storage is full",
      signed_out: "Please sign in again", blocked: "Needs your attention", error: "Needs your attention" }[ph] || "Moving your photos…");
    // The ring counts bytes (big videos dominate), the sentence counts files: say both plainly.
    m.msg = pr ? `${hn(pr.uploaded_files)} of ${hn(pr.uploaded_files + pr.remaining_files)} photos and videos are safely in Google Photos (${hb(pr.uploaded_bytes)} of ${hb(pr.total_bytes)}).` : "";
    if (!["uploading", "preparing", "retrying", "waiting_scan"].includes(ph) && up.message) m.msg = up.message;
    if (ph === "daily_limit" && up.resume_at) m.msg += " It continues by itself around " + new Date(up.resume_at).toLocaleString() + ".";
    m.hint = [leftText(d.time_left), prepText(up)].filter(Boolean).join(" ");
    if (ph === "waiting_google" && up.limit) {
      // Google's limit can last hours: show plainly that Photo Mover is alive and keeps trying.
      const L = up.limit, now = L.now || Date.now() / 1000;
      const next = Math.max(0, L.next_try - now);
      m.title = "Still working — waiting for Google";
      m.ringOpts.busy = true;
      m.msg = "Google Photos has asked Photo Mover to slow down for a while. This is a normal Google limit after a lot of " +
        "videos, and it lifts by itself, often within a few hours. Photo Mover keeps checking automatically and continues the " +
        "moment Google is ready. This is a limit on Google's side for very large videos: nothing is wrong with this " +
        "computer, the internet or your files. You don't need to do anything, and nothing is lost." +
        (d.background ? " You can close this window." : "");
      m.hint = `Waiting ${hdur(now - L.since)} so far · checked with Google ${hn(L.tries)} time${L.tries === 1 ? "" : "s"} · ` +
        `last check ${hdur(now - L.last_try)} ago · ` + (next > 1 ? `next check in ${hdur(next)}` : "checking now…") +
        (pr ? ` · ${hn(pr.uploaded_files)} of ${hn(pr.uploaded_files + pr.remaining_files)} items already safe in Google Photos.` : "") +
        (d.time_left ? " " + leftText(d.time_left) : "");
    }
    if (ph === "pacing") {
      m.ringOpts.busy = true;
      m.msg = "Photo Mover is adding the large videos a little at a time, because Google only accepts so many per hour. " +
        "This is a limit on Google's side, not a problem with this computer or the internet. " +
        "It keeps going by itself; you don't need to do anything.";
      const q = up.pacing;
      if (q && q.gated && q.next_at) {
        const at = new Date(q.next_at * 1000);
        m.hint = `Next large video at about ${at.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}. ` +
          "\"Try now\" sends it straight away, but adding large videos faster can make Google pause for hours." +
          (d.time_left ? " " + leftText(d.time_left) : "");
        m.acts.push(["trybig", "Try now", true]);
      }
    }
    if (job.running && job.kind === "scan") {
      // Moving while still looking: the totals grow as more photos are found.
      if (ph === "waiting_scan") m.title = "Moving your photos…";
      m.ringOpts.busy = true;
      m.hint = "Still looking through the drive (" + hn(job.progress.done) + " files looked at in this step). More photos join as they are found.";
    }
    if (ph === "signed_out") {
      // Google needs a new sign-in; that is only allowed once the upload has stopped.
      m.acts.push(["stopsignin", "Sign in again"]);
      m.hint = "Moving pauses while you sign in, then continues where it stopped.";
      return m;
    }
    if (paused) m.acts.push(["resume", "Resume"]); else if (ph !== "stopping") m.acts.push(["pause", "Pause", true]);
    if (ph !== "stopping") m.acts.push(["upstop", "Stop", true]);
    return m;
  }
  if (d.auto_resume_in !== null && d.auto_resume_in !== undefined) {
    m.step = 3; m.ring = pr ? pr.percent / 100 : 0; m.ringOpts = { busy: true, sub: "of the data" };
    m.title = "Continuing where it left off…";
    m.msg = "Photo Mover was interrupted while moving your photos (for example by a power cut or a restart). " +
      (d.auto_resume_in > 0 ? `It continues by itself in ${d.auto_resume_in} seconds.` : "It continues by itself as soon as it can.");
    const acct = d.account || {};
    if (acct.client && !acct.signed_in) {
      m.title = "Sign in to continue";
      m.msg = "Photo Mover was interrupted while moving your photos. Sign in to Google again and it continues by itself.";
      m.acts.push(["signin", "Sign in with Google…"], ["autocancel", "Not now", true]);
      return m;
    }
    if (acct.signed_in && !acct.confirmed) {
      m.title = "Confirm the account to continue";
      m.msg = `Is ${acct.email} the right Google account? Confirm it and Photo Mover continues by itself.`;
      m.acts.push(["confirm", "Yes, use this account"], ["autocancel", "Not now", true]);
      return m;
    }
    if (d.auto_resume_note) m.hint = "Waiting: " + d.auto_resume_note + " (trying again every 30 seconds)";
    m.acts.push(["upload", "Continue now"], ["autocancel", "Not now", true]);
    return m;
  }
  if (job.running) {
    const p = job.progress;
    let pct = null;
    if (p.bytes_total) pct = p.bytes_done / p.bytes_total; else if (p.total) pct = p.done / p.total;
    m.step = job.kind === "verify" ? 3 : 2;
    m.ring = pct; m.ringOpts = { busy: true, icon: pct === null ? "search" : "", sub: pct === null ? "" : "done" };
    m.title = { verify: "Double-checking with Google Photos…", plan: "Getting ready…", selftest: "Running a self-test…",
      gather: "Gathering date-fixed copies…" }[job.kind] || "Looking through your photos…";
    m.msg = pct === null ? hn(p.done) + " files looked at so far." : (job.kind === "verify" ? "Making sure every photo arrived." : "Finding photos and videos, and skipping duplicates. Nothing on your drive is changed.");
    if (job.kind === "scan" && !job.cancelling) {
      const canUp = a.signed_in && a.confirmed;
      if (d.upload_during_scan && canUp) {
        m.acts.push(["upload", "Start moving now"]);
        m.hint = "Photos that might be duplicates wait until looking is finished, so nothing is sent twice.";
      }
      if (canUp) m.toggle = true;
      m.acts.push(["stopjob", "Stop", true]);
    }
    if (job.cancelling) m.hint = "Stopping…";
    return m;
  }

  // Step 1: Google account
  if (!a.client) {
    m.title = "Connect Google Photos"; m.ringOpts = { icon: "google" };
    m.msg = "Photo Mover needs a Google key file (a .json file) once. If you don't have one yet, \"How to set up Google\" shows how to make it (about 15 minutes).";
    m.acts.push(["client", "Choose key file…"]);
    m.acts.push(["guide", "How to set up Google", true]);
    return m;
  }
  if (!a.signed_in) {
    m.title = "Sign in to Google"; m.ringOpts = { icon: "google" };
    m.msg = "Sign in with the Google account whose Google Photos should receive your pictures.";
    if (a.error) m.hint = "Last try: " + a.error;
    m.acts.push(["signin", "Sign in with Google"]);
    return m;
  }
  if (a.missing_scopes && a.missing_scopes.length) {
    m.title = "Google needs one more permission"; m.ringOpts = { icon: "google" };
    m.msg = "Sign in again and tick every box Google shows, so Photo Mover may add photos to Google Photos.";
    m.acts.push(["signin", "Sign in with Google"]);
    return m;
  }
  if (!a.confirmed) {
    m.title = "Is this the right account?"; m.ringOpts = { icon: "google" };
    m.msg = h("span", {}, "Your photos will go to ", h("b", {}, a.email || ""), ".");
    if (!a.domain_ok) m.hint = `Careful: this is not a @${a.expected_domain} account.`;
    m.acts.push(["confirm", "Yes, use this account"], ["signout", "Use a different account", true]);
    return m;
  }
  // Step 2: photos
  m.step = 2;
  if (!src.length) {
    m.title = "Choose your photos"; m.ringOpts = { icon: "drive" };
    m.msg = "Plug in the external drive, then pick the folder that holds your photos — or the whole drive.";
    m.acts.push(["pick", "Choose folder…"]);
    return m;
  }
  // The drive only matters while there is still something to read from it.
  const needDrive = !scanned || !(pr && pr.done);
  const off = needDrive && src.find((x) => !x.connected), noperm = needDrive && src.find((x) => x.connected && !x.readable);
  if (off) {
    m.title = "Plug in your drive"; m.ringOpts = { icon: "drive" };
    m.msg = h("span", {}, "Connect the drive ", h("b", {}, off.volume_name_at_add || ""), ". Photo Mover notices it by itself.");
    return m;
  }
  if (noperm) {
    m.title = "Allow access to the drive"; m.ringOpts = { icon: "alert" };
    m.msg = "The Mac is not letting Photo Mover read the drive yet.";
    m.hint = "System Settings → Privacy & Security → Files and Folders → Terminal → turn on Removable Volumes. Then quit Terminal (⌘Q) and start Photo Mover again.";
    return m;
  }
  if (!scanned) {
    const lastScan = job.last && job.last.kind === "scan" && !job.last.ok ? job.last : null;
    const stopped = lastScan && /stopped|cancel/i.test(lastScan.message || "");
    const failed = lastScan && !stopped;
    const empty = s.total_files === 0 && src.every((x) => x.last_scan_completed_at);
    if (failed) {
      m.title = "Looking through the photos didn't finish"; m.ringOpts = { icon: "alert" };
      m.msg = "Make sure the drive is plugged in, then try again. It continues where it stopped.";
      m.hint = "Details: " + (lastScan.message || "");
      m.acts.push(["scan", "Try again"]);
      m.toggle = true;
    } else if (empty) {
      m.title = "No photos found here"; m.ringOpts = { icon: "search" };
      m.msg = "That folder has no photos or videos. Choose another folder.";
      m.acts.push(["pick", "Choose another folder…"], ["scan", "Look again", true]);
    } else {
      m.title = "Look through your photos"; m.ringOpts = { icon: "search" };
      m.msg = stopped ? "Looking was stopped earlier. Continue — it picks up where it stopped."
        : "Photo Mover makes a list of every photo and video and spots duplicates. Nothing on the drive is changed.";
      m.acts.push(["scan", stopped ? "Continue looking" : "Start looking"]);
      m.toggle = true;
    }
    return m;
  }
  // Step 3: upload
  m.step = 3;
  const total = pr ? pr.uploaded_files + pr.remaining_files : s.ready.count;
  if (v && v.failed) {
    m.title = "A few files didn't make it"; m.ring = pr ? pr.percent / 100 : 0; m.ringOpts = { sub: "of the data" };
    m.msg = `${hn(v.failed)} file(s) could not be moved yet.`;
    if (retriedOnce) { m.acts.push(["failedlist", "See which"], ["retry", "Try again", true]); m.hint = "If they keep failing, the list says why."; }
    else m.acts.push(["retry", "Try them again"], ["failedlist", "See which", true]);
    return m;
  }
  if (pr && pr.total_bytes === 0) {
    m.title = "Nothing new to move"; m.ringOpts = { icon: "search" };
    m.msg = "Everything found here is a duplicate or can't go to Google Photos.";
    m.acts.push(["pick", "Choose another folder…"], ["wontlist", "See which", true]);
    return m;
  }
  if (pr && pr.done) {
    if (v && v.state === "red" && !v.failed && !v.pending) {
      m.title = "Some folders couldn't be opened"; m.ringOpts = { icon: "alert" };
      m.msg = "Their photos were not looked at. Allow access to the drive (see the hint), then look again.";
      m.hint = v.message;
      m.acts.push(["scan", "Look again"]);
      return m;
    }
    if (v && v.state === "unverified" && v.processing && v.verified) {
      m.title = "Almost there"; m.ring = 1; m.ringOpts = { done: true, icon: "cloud" };
      m.msg = `Everything is uploaded. Google is still preparing ${hn(v.processing)} video(s); that can take up to an hour.`;
      m.hint = "Photo Mover checks again by itself every 10 minutes while this page is open.";
      m.acts.push(["verify", "Check now", true], ["pick", "Add more photos…", true], ["scan", "Look for new photos", true]);
      autoRecheck(d);
      return m;
    }
    if (v && v.state === "green") {
      m.title = "All done!"; m.ring = 1; m.ringOpts = { done: true, icon: "check" };
      m.msg = `All ${hn(pr.uploaded_files)} photos and videos are safely in Google Photos, checked one by one.`;
      const known = s.flags && s.flags.matched_existing ? s.flags.matched_existing.count : 0;
      if (known) m.hint = `${hn(known)} of them were already in your Google Photos, so Google kept the copy it had.`;
      m.acts.push(["pick", "Add more photos…", true], ["scan", "Look for new photos", true],
                  ["report", "Save a report", true]);
      return m;
    }
    m.title = "Upload finished!"; m.ring = 1; m.ringOpts = { done: true, icon: "cloud" };
    m.msg = "One last step: let Photo Mover check with Google Photos that every file arrived.";
    m.acts.push(["verify", "Check everything"], ["pick", "Add more photos…", true], ["scan", "Look for new photos", true]);
    return m;
  }
  const again = pr && pr.uploaded_files > 0;
  m.title = again ? "Ready to continue" : "Ready to move your photos";
  m.ring = pr ? pr.percent / 100 : 0; m.ringOpts = again ? { sub: "of the data" } : { icon: "upload" };
  m.msg = h("span", {}, again ? "Still to go: " : "", h("b", {}, `${hn(pr ? pr.remaining_files : total)} photos and videos`),
    ` (${hb(pr ? pr.remaining_bytes : s.ready.bytes)})`, again ? "." : " will go to Google Photos, in albums named after your folders.");
  m.hint = again ? "It picks up exactly where it stopped. Added photos to the folder since? Press \"Look for new photos\" first." : "Large libraries take a few days. You can pause at any time.";
  m.acts.push(["upload", again ? "Continue" : "Start moving photos"]);
  if (again) m.acts.push(["scan", "Look for new photos", true]);
  // Stopped partway: a check of what is already there is a good early look (e.g. how much Google
  // already had in the library).
  if (again && v && v.done_unverified) m.acts.push(["verify", "Check what's moved so far", true]);
  return m;
}

// While Google is still preparing videos, check again now and then (one Google request per 50 files).
let lastAutoCheck = Date.now();
function autoRecheck(d) {
  if (d.job.running || (d.upload && d.upload.running) || Date.now() - lastAutoCheck < 10 * 60 * 1000) return;
  lastAutoCheck = Date.now();
  api("/api/verify", { body: {} }).catch(() => { /* busy: try again next time */ });
}

function renderSimple(d) {
  if (!d) return;
  const m = simpleModel(d);
  setRing(m.ring, m.ringOpts);
  $("s-title").textContent = m.title;
  const msgEl = $("s-msg"), msgNew = fresh(msgEl); msgNew.append(m.msg || ""); swapKids(msgEl, msgNew);
  $("s-hint").textContent = m.hint || "";
  $("s-toggle").classList.toggle("hidden", !m.toggle);
  if (document.activeElement !== $("s-toggle-cb")) $("s-toggle-cb").checked = !!d.upload_during_scan;
  const actEl = $("s-action"), actNew = fresh(actEl);
  for (const [act, label, second] of m.acts) actNew.append(h("button", { class: "s-btn" + (second ? " second" : ""), "data-act": act, disabled: inFlight.has(act) }, label));
  swapKids(actEl, actNew);

  // steps
  const a = d.account || {}, src = d.sources || [];
  const stepsEl = $("s-steps"), st = fresh(stepsEl);
  const stepCard = (n, title, detail, state, full) => h("div", { class: "s-step " + state },
    h("div", { class: "dot" }, state === "done" ? "✓" : state === "warn" ? "!" : String(n)),
    h("div", {}, h("div", { class: "t" }, title), h("div", { class: "d", title: full || "" }, detail)));
  const s1done = a.signed_in && a.confirmed;
  st.append(stepCard(1, "Google account", s1done ? a.email : (a.signed_in ? "Confirm the account" : "Not connected yet"),
    s1done ? (a.domain_ok ? "done" : "warn") : (m.step === 1 ? "now" : "")));
  const s2done = m.step === 3;
  // Just the folder's own name (the whole path wraps badly in a small card); the full path on hover.
  const fullPaths = src.map((x) => x.path || ((x.volume_name_at_add || "") + "/" + (x.root_relpath || "")).replace(/\/+/g, "/").replace(/\/$/, ""));
  const names = src.map((x, i) => fullPaths[i].replace(/[\\/]+$/, "").split(/[\\/]/).pop() || x.volume_name_at_add || fullPaths[i]);
  st.append(stepCard(2, "Your photos", src.length ? names.join(", ") : "No folder chosen yet",
    s2done ? "done" : (m.step === 2 ? "now" : ""), fullPaths.join("\n")));
  const allDone = d.verify && d.verify.state === "green" && d.progress && d.progress.done;
  st.append(stepCard(3, "Move to Google Photos", allDone ? "Done and checked" : (d.progress && d.progress.uploaded_files ? hn(d.progress.uploaded_files) + " moved so far" : "Waiting"),
    allDone ? "done" : (m.step === 3 ? "now" : "")));
  swapKids(stepsEl, st);

  $("s-foot").textContent = d.background
    ? "You can close this window at any time: Photo Mover keeps working in the background, and your progress is always saved. To stop it completely, click Quit (top right)."
    : d.platform === "darwin"
    ? "Keep this Mac plugged in and the Terminal window open while photos are moving. You can close this browser tab at any time — your progress is always saved."
    : "Keep this computer on and the Photo Mover window (Terminal/Ubuntu) open while photos are moving. You can close this browser tab at any time — your progress is always saved.";
  // stats
  const s = d.summary, pr = d.progress;
  const scannedAny = s.total_files > 0;
  $("s-stats").classList.toggle("hidden", !scannedAny);
  $("s-n-total").textContent = pr ? hn(pr.uploaded_files + pr.remaining_files) : hn(s.ready.count);
  $("s-n-done").textContent = hn(s.uploaded.count);
  $("s-n-dupes").textContent = hn(s.duplicates.count);
  const wontEl = $("s-wont"), wontNew = fresh(wontEl);
  if (scannedAny && s.wont_upload.count) wontNew.append(`${hn(s.wont_upload.count)} other file(s) can't go to Google Photos (for example, they aren't photos). `,
    h("button", { class: "linklike", "data-act": "wontlist" }, "See which"));
  swapKids(wontEl, wontNew);
}

let retriedOnce = false;
const inFlight = new Set();
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
// Open the sign-in tab straight away (still inside the click, so Safari allows it), then send it to
// Google once Photo Mover has the address. `before` runs in between (e.g. stopping the upload).
// Inside the Photo Mover app window (Mac), pages that need a real browser open there.
const IN_APP = () => !!(window.pywebview && window.pywebview.api);
const TOKEN = new URLSearchParams(location.search).get("t") || "";
function openExternal(url) { return window.pywebview.api.open_external(url); }
document.addEventListener("click", (e) => {
  const a = e.target.closest && e.target.closest("a[href]");
  if (!a || !IN_APP()) return;
  const href = new URL(a.getAttribute("href"), location.href);
  if (href.origin !== location.origin && !a.target) return;
  e.preventDefault();
  if (href.origin === location.origin && TOKEN) href.searchParams.set("t", TOKEN);  // the browser has no cookie
  openExternal(href.toString());
}, true);
// The Google setup guide opens in the real browser, next to Google Cloud, where it is followed.
function openGuide(anchor) {
  const url = location.origin + "/google-setup" + (anchor || "");
  if (IN_APP()) return openExternal(url);
  window.open(url, "_blank");
}
async function openSignin(before) {
  if (IN_APP()) {
    if (before) await before();
    const r = await api("/api/auth/start", { body: {} });
    await openExternal(r.url);
    toast("Finish signing in in your browser, then come back to this window.", 12000);
    return;
  }
  let w = null;
  try { w = window.open("", "_blank"); } catch (e) { w = null; }
  if (w) { try { w.document.write("<p style='font:16px -apple-system,sans-serif;padding:24px'>Connecting to Google…</p>"); } catch (e) { /* ignore */ } }
  try {
    if (before) await before();
    const r = await api("/api/auth/start", { body: {} });
    if (w && !w.closed) { w.location.href = r.url; toast("Finish signing in in the new tab, then come back here.", 9000); return; }
    toast(h("span", {}, "Your browser blocked the sign-in window. ", h("a", { href: r.url, target: "_blank" }, "Click here to sign in with Google.")), 60000);
  } catch (e) { if (w && !w.closed) w.close(); throw e; }
}
const SIMPLE_ACTS = {
  client: async () => { $("s-client-file").value = ""; $("s-client-file").click(); },
  guide: async () => openGuide(""),
  signin: () => openSignin(null),
  stopsignin: () => openSignin(async () => {
    toast("Pausing the upload so you can sign in…", 8000);
    await api("/api/upload/stop", { body: {} });
    for (let i = 0; i < 180 && STATE && STATE.upload && STATE.upload.running; i++) await sleep(1000);
  }),
  confirm: async () => {
    const email = STATE && STATE.account && STATE.account.email;
    if (!email) return;
    await api("/api/auth/confirm", { body: { email } });
    toast(STATE.auto_resume_in != null ? "Thanks! Continuing where it left off." : "Thanks! Next: choose your photos.");
  },
  signout: async () => {
    if (!confirm("Sign out and use a different Google account?")) return;
    await api("/api/auth/signout", { body: {} });
  },
  pick: async () => {
    if (STATE && STATE.platform === "darwin") toast("A box to choose the folder is opening. If you don't see it, it may be behind this " + (IN_APP() ? "window" : "browser") + ".", 8000);
    let d = await api("/api/sources/pick", { body: {} });
    if (d.error && STATE && STATE.platform !== "darwin") {
      // No Mac folder window here (e.g. testing on a Windows PC): ask for the path instead.
      const path = window.prompt("Type or paste the folder path (for example C:\\Users\\you\\Pictures\\photos):", "");
      if (!path) return;
      const r = await api("/api/sources/add", { body: { path: path.trim() } });
      d = { error: null, results: [r] };
    }
    if (d.error) toast(d.error, 9000);
    for (const r of d.results || []) toast(r.message, 8000);
    // A newly added folder is listed straight away; look through it without another click.
    if ((d.results || []).some((r) => r.ok) && STATE && !STATE.job.running && !(STATE.upload && STATE.upload.running)) {
      await api("/api/scan", { body: {} }).catch((e) => toast(e.message, 8000));
    }
  },
  scan: async () => {
    await api("/api/scan", { body: {} });
    const a = STATE && STATE.account;
    if (STATE && STATE.upload_during_scan && a && a.signed_in && a.confirmed) {
      await sleep(400);  // let the scan get going first
      await startUpload();
    }
  },
  stopjob: async () => { await api("/api/cancel", { body: {} }); toast("Stopping safely… progress is saved."); },
  upload: startUpload,
  autocancel: async () => { await api("/api/upload/auto-cancel", { body: {} }); },
  pause: async () => { await api("/api/upload/pause", { body: {} }); },
  resume: async () => { await api("/api/upload/resume", { body: {} }); },
  trybig: async () => {
    const r = await api("/api/upload/try-big-now", { body: {} });
    toast(r.ok ? "Sending the next large video to Google now." : "No large video is waiting right now.", 8000);
  },
  upstop: async () => {
    if (!confirm("Stop moving photos? Everything moved so far is kept, and Continue picks up where it stopped.")) return;
    await api("/api/upload/stop", { body: {} });
  },
  verify: async () => { await api("/api/verify", { body: {} }); },
  retry: async () => { retriedOnce = true; await api("/api/retry", { body: {} }); await startUpload(); },
  failedlist: async () => { $("cat").value = "status:failed"; show("report"); },
  wontlist: async () => { $("cat").value = "wont_all"; show("report"); },
  report: async () => {
    const d = await api("/api/report", { body: {} });
    const el = $("s-extra"); clear(el);
    el.append("Report saved. ", h("a", { href: "/api/download/report/" + encodeURIComponent(d.html_name), target: "_blank" }, "Open the report"),
      "  ·  ", h("a", { href: "/api/download/report/" + encodeURIComponent(d.csv_name) }, "Download it as a spreadsheet (CSV)"));
  },
};
$("screen-simple").addEventListener("click", (e) => {
  const el = e.target.closest("[data-act]");
  const act = el && el.dataset.act;
  if (!act || !SIMPLE_ACTS[act] || inFlight.has(act)) return;  // one click at a time per action
  inFlight.add(act);
  if (STATE) renderSimple(STATE);
  guarded(null, SIMPLE_ACTS[act]).finally(() => { inFlight.delete(act); if (STATE) renderSimple(STATE); });
});
$("s-toggle-cb").onchange = (e) => guarded(null, async () => {
  const on = e.target.checked;
  const r = await api("/api/settings", { body: { upload_during_scan: on } });
  if (r.errors && r.errors.upload_during_scan) { e.target.checked = !on; toast(r.errors.upload_during_scan, 8000); return; }
  if (STATE) { STATE.upload_during_scan = on; renderSimple(STATE); }
  toast(on ? "On: photos start moving while Photo Mover is still looking." : "Off: Photo Mover looks through everything first.");
});
$("s-client-file").onchange = (e) => guarded(null, async () => {
  const f = e.target.files[0]; if (!f) return;
  await api("/api/auth/client", { body: { json: await f.text() } });
  toast("Key file saved. Now sign in.");
  lastSetupKey = null;
});

// ------------------------------------------------------------------ start
window.addEventListener("error", (e) => toast("UI error: " + e.message, 8000));
setMode(MODE, location.hash.length > 1 ? location.hash.slice(1) : "overview");
connect();
api("/api/state").then(render).catch((e) => toast(e.message, 8000));
