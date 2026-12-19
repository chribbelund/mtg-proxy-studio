// Proxy Studio front end: projects, card grid, art picker, PDF jobs.
import * as render from "./render.js";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const hasGpu = render.hasGpu();
const state = { meta: null, project: null, filter: "all", saveTimer: null, aheadTimer: null, job: null };

async function api(path, opts = {}) {
  const init = { ...opts, headers: { ...(opts.headers || {}) } };
  if (opts.json !== undefined) {
    init.body = JSON.stringify(opts.json);
    init.headers["Content-Type"] = "application/json";
  }
  const r = await fetch(path, init);
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail || detail; } catch {}
    throw new Error(detail);
  }
  return r.status === 204 ? null : r.json();
}

let toastTimer;
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), 4200);
}

const fmtDate = (ts) => new Date(ts * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
const fmtSize = (b) => (b > 1e6 ? `${(b / 1e6).toFixed(1)} MB` : `${Math.round(b / 1e3)} KB`);
// Google Drive's thumbnail links answer with a redirect that browsers may not cache. Link to
// its target instead, as a JPEG at about twice the size it is shown.
function thumbUrl(url) {
  const m = /^https:\/\/drive\.google\.com\/thumbnail\?.*\bid=([\w-]+)/.exec(url || "");
  return m ? `https://lh3.googleusercontent.com/d/${m[1]}=w400-h400-rj` : url;
}
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;

// ------------------------------------------------------------------ routing
async function route() {
  const m = location.hash.match(/^#\/p\/([a-f0-9]{12})/);
  if (m) return openProject(m[1]);
  return showProjects();
}
window.addEventListener("hashchange", route);

async function newProject() {
  const p = await api("/api/projects", { method: "POST", json: {} });
  location.hash = `#/p/${p.id}`;
}
$("#newProject").addEventListener("click", newProject);
$("#newProjectTop").addEventListener("click", newProject);

// ------------------------------------------------------------------ projects list
async function showProjects() {
  state.project = null;
  $("#editorView").hidden = true;
  $("#topbarProject").hidden = true;
  $("#projectsView").hidden = false;
  $("#navProjects").hidden = true;
  document.title = "Projects · Proxy Studio";
  const list = await api("/api/projects");
  $("#projectsEmpty").hidden = list.length > 0;
  $("#projectList").innerHTML = list.map((p) => {
    const fan = (p.thumbs.length ? p.thumbs : [null]).map((t, i) =>
      t ? `<img${thumbUrl(t) !== t ? ` class="bleed"` : ""} src="${esc(thumbUrl(t))}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" style="left:${i * 26}px;transform:rotate(${(i - 2) * 3}deg)">`
        : `<span class="blank" style="left:0"></span>`).join("");
    const review = p.needs_review ? ` · <span class="warn">${plural(p.needs_review, "card")} to check</span>` : "";
    const last = p.last_pdf
      ? `<a class="btn small" href="/api/projects/${p.id}/pdfs/${encodeURIComponent(p.last_pdf.file)}" target="_blank">Latest PDF</a>` : "";
    return `<li class="project">
      <div class="fan">${fan}</div>
      <div>
        <h2><a href="#/p/${p.id}">${esc(p.name)}</a></h2>
        <div class="facts">${plural(p.total, "card")} (${p.unique} unique) · ${esc(p.template || "")} · ${plural(p.pdfs, "PDF")}${review}</div>
        <div class="facts">Edited ${fmtDate(p.updated)}</div>
      </div>
      <div class="acts">
        ${last}
        <a class="btn small" href="#/p/${p.id}">Open</a>
        <button class="btn small" data-dup="${p.id}" type="button">Duplicate</button>
        <button class="btn small danger" data-del="${p.id}" data-name="${esc(p.name)}" type="button">Delete</button>
      </div>
    </li>`;
  }).join("");
}

$("#projectList").addEventListener("click", async (e) => {
  const dup = e.target.closest("[data-dup]");
  const del = e.target.closest("[data-del]");
  if (dup) {
    await api(`/api/projects/${dup.dataset.dup}/duplicate`, { method: "POST" });
    toast("Project duplicated");
    showProjects();
  } else if (del) {
    if (!confirm(`Delete "${del.dataset.name}" and its PDFs? This cannot be undone.`)) return;
    await api(`/api/projects/${del.dataset.del}`, { method: "DELETE" });
    toast("Project deleted");
    showProjects();
  }
});

// ------------------------------------------------------------------ editor
async function openProject(id) {
  const meta = state.meta || api("/api/meta");
  try {
    state.project = await api(`/api/projects/${id}`);
    state.meta = await meta;
  } catch {
    toast("That project no longer exists.");
    location.hash = "#/projects";
    return;
  }
  $("#projectsView").hidden = true;
  $("#editorView").hidden = false;
  $("#topbarProject").hidden = false;
  $("#navProjects").hidden = false;
  $("#projectName").value = state.project.name;
  $("#saveState").textContent = "";
  document.title = `${state.project.name} · Proxy Studio`;
  renderSettings();
  renderGrid();
  renderPdfs();
  showJob();
  scheduleAhead();
}

function scheduleSave() {
  $("#saveState").textContent = "Saving…";
  clearTimeout(state.saveTimer);
  state.saveTimer = setTimeout(saveNow, 500);
}
async function saveNow() {
  clearTimeout(state.saveTimer);
  const p = state.project;
  if (!p) return;
  try {
    const saved = await api(`/api/projects/${p.id}`, { method: "PUT", json: { name: p.name, cards: p.cards, settings: p.settings } });
    p.updated = saved.updated;
    scheduleAhead();
    $("#saveState").textContent = "Saved";
  } catch (e) {
    $("#saveState").textContent = "Not saved";
    toast(`Could not save: ${e.message}`);
  }
}

$("#projectName").addEventListener("input", (e) => {
  state.project.name = e.target.value || "Untitled deck";
  document.title = `${state.project.name} · Proxy Studio`;
  scheduleSave();
});

// ---------- settings
function renderSettings() {
  const s = state.project.settings;
  const sel = $("#setTemplate");
  const groups = {};
  for (const t of state.meta.templates) {
    const g = t.kind === "specialty" ? "Specialty layouts" : `${t.paper.toUpperCase().replace("_", " ")} paper`;
    (groups[g] ||= []).push(t);
  }
  sel.innerHTML = Object.entries(groups).map(([g, ts]) =>
    `<optgroup label="${esc(g)}">${ts.map((t) =>
      `<option value="${esc(t.id)}">${esc(t.id)}</option>`).join("")}</optgroup>`).join("");
  sel.value = s.template;
  $("#setRegistration").value = String(s.registration);
  $("#setPpi").value = String(s.ppi);
  $("#setUpscale").checked = !!s.upscale;
  hasGpu.then((gpu) => {
    $("#upscaleHint").textContent = gpu
      ? "Real-ESRGAN runs on your graphics card, in this browser. Results are cached."
      : "This browser has no WebGPU, so Real-ESRGAN runs on the processor, which is slow. Chrome or Edge can use your graphics card.";
  });
  $("#setBack").value = s.back;
  $("#optTokens").checked = !!s.import_tokens;
  $("#optMaybe").checked = !!s.import_maybeboard;
  $("#setCorners").value = s.extend_corners || "";
  $("#setLabel").value = s.label || "";
  $("#setQuality").value = s.quality;
  updateTemplateLink();
  updateBackRow();
}

function updateBackHint() {
  const n = state.project.settings.back === "none" ? state.project.cards.filter((c) => c.faces.length > 1).length : 0;
  $("#backHint").textContent = n ? `${plural(n, "double-faced card")} will print without ${n === 1 ? "its" : "their"} second face.` : "";
}

function updateTemplateLink() {
  const t = state.meta.templates.find((x) => x.id === state.project.settings.template);
  const a = $("#templateDownload");
  a.hidden = !(t && t.file);
  if (t && t.file) a.href = `/api/templates/${t.file}`;
}

function updateBackRow() {
  const custom = state.project.settings.back === "custom";
  $("#customBackRow").hidden = !custom;
  if (custom) $("#customBackImg").src = `/api/projects/${state.project.id}/back?t=${Date.now()}`;
}
$("#customBackImg").addEventListener("error", (e) => e.target.removeAttribute("src"));

const bindSetting = (id, key, parse = (v) => v, evt = "change") =>
  $(id).addEventListener(evt, (e) => {
    const el = e.target;
    state.project.settings[key] = parse(el.type === "checkbox" ? el.checked : el.value);
    if (key === "template") updateTemplateLink();
    if (key === "back") { updateBackRow(); updateBackHint(); }
    scheduleSave();
  });
bindSetting("#setTemplate", "template");
bindSetting("#optTokens", "import_tokens");
bindSetting("#optMaybe", "import_maybeboard");
bindSetting("#setRegistration", "registration");
bindSetting("#setPpi", "ppi", Number);
bindSetting("#setUpscale", "upscale");
bindSetting("#setBack", "back");
bindSetting("#setCorners", "extend_corners", (v) => v.trim(), "input");
bindSetting("#setLabel", "label", (v) => v, "input");
bindSetting("#setQuality", "quality", (v) => Math.min(100, Math.max(50, Number(v) || 100)), "input");

$("#backFile").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  try { (await createImageBitmap(file)).close(); }
  catch { e.target.value = ""; return toast("That file is not an image this browser can read."); }
  const fd = new FormData();
  fd.append("file", file);
  try {
    await api(`/api/projects/${state.project.id}/back`, { method: "POST", body: fd });
    state.project.settings.back = "custom";
    updateBackRow();
    toast("Card back uploaded");
  } catch (err) { toast(err.message); }
  e.target.value = "";
});

// ---------- adding cards
async function addCards(text) {
  const status = $("#addStatus");
  const btn = $("#addDeck");
  btn.disabled = true;
  status.textContent = "Looking up cards and picking art…";
  try {
    const s = state.project.settings;
    const res = await api("/api/resolve", { method: "POST", json: {
      text, include_tokens: !!s.import_tokens, include_maybeboard: !!s.import_maybeboard } });
    let added = 0;
    for (const c of res.cards) {
      const same = state.project.cards.find((x) => x.oracle_id === c.oracle_id && x.oracle_id && c.reason !== "pinned" && x.reason !== "pinned");
      if (same) same.qty += c.qty;
      else state.project.cards.push(c);
      added += c.qty;
    }
    // A new project takes the name of the first imported deck.
    if (res.deck_names?.length && /^Untitled deck/.test(state.project.name)) {
      state.project.name = res.deck_names[0];
      $("#projectName").value = state.project.name;
      document.title = `${state.project.name} · Proxy Studio`;
    }
    renderGrid();
    scheduleSave();
    const review = res.cards.filter((c) => c.reason !== "official" && c.reason !== "pinned").length;
    let msg = res.deck_names?.length
      ? `Imported ${res.deck_names.map((n) => `“${n}”`).join(", ")}: ${plural(added, "card")}.`
      : `Added ${plural(added, "card")}.`;
    if (review) msg += ` ${plural(review, "card")} had no high-res official art; they're marked on the mat.`;
    if (res.not_found.length) msg += ` Not found: ${res.not_found.join(", ")}.`;
    status.textContent = msg;
    return res;
  } catch (e) {
    status.textContent = `Could not add cards: ${e.message}`;
  } finally {
    btn.disabled = false;
  }
}

$("#addDeck").addEventListener("click", async () => {
  const text = $("#deckText").value.trim();
  if (!text) { $("#addStatus").textContent = "Paste one card per line, like “4 Lightning Bolt”, or an Archidekt or Moxfield deck link."; return; }
  const res = await addCards(text);
  if (res && !res.not_found.length) $("#deckText").value = "";
});

// autocomplete
const search = $("#searchInput");
const sugg = $("#suggestions");
let suggTimer, suggIndex = -1, suggItems = [];
const suggCache = new Map();
search.addEventListener("input", () => {
  clearTimeout(suggTimer);
  const q = search.value.trim();
  if (q.length < 2) return closeSugg();
  suggTimer = setTimeout(async () => {
    const key = q.toLowerCase();
    const items = suggCache.get(key) || await api(`/api/autocomplete?q=${encodeURIComponent(q)}`).catch(() => []);
    if (items.length) suggCache.set(key, items);
    if (search.value.trim() !== q) return; // typed on meanwhile
    suggItems = items;
    suggIndex = -1;
    renderSugg();
  }, 180);
});
function renderSugg() {
  if (!suggItems.length) return closeSugg();
  sugg.innerHTML = suggItems.map((n, i) => `<li role="option" id="sg${i}" aria-selected="${i === suggIndex}" data-i="${i}">${esc(n)}</li>`).join("");
  sugg.hidden = false;
  search.setAttribute("aria-expanded", "true");
  search.setAttribute("aria-activedescendant", suggIndex >= 0 ? `sg${suggIndex}` : "");
}
function closeSugg() { sugg.hidden = true; search.setAttribute("aria-expanded", "false"); suggItems = []; }
async function pickSugg(i) {
  const name = suggItems[i];
  closeSugg();
  search.value = "";
  if (name) await addCards(`1 ${name}`);
}
search.addEventListener("keydown", (e) => {
  if (e.key === "ArrowDown" && suggItems.length) { suggIndex = (suggIndex + 1) % suggItems.length; renderSugg(); e.preventDefault(); }
  else if (e.key === "ArrowUp" && suggItems.length) { suggIndex = (suggIndex - 1 + suggItems.length) % suggItems.length; renderSugg(); e.preventDefault(); }
  else if (e.key === "Enter") {
    e.preventDefault();
    if (suggIndex >= 0) pickSugg(suggIndex);
    else if (search.value.trim()) { const v = search.value.trim(); closeSugg(); search.value = ""; addCards(/^https?:\/\/|archidekt\.com|moxfield\.com/i.test(v) ? v : `1 ${v}`); }
  } else if (e.key === "Escape") closeSugg();
});
sugg.addEventListener("mousedown", (e) => { const li = e.target.closest("li"); if (li) { e.preventDefault(); pickSugg(Number(li.dataset.i)); } });
search.addEventListener("blur", () => setTimeout(closeSugg, 150));

// ---------- grid
function cardStatus(c) {
  if (c.manual) return "manual";
  if (c.reason === "official" || c.reason === "pinned") return "official";
  if (c.reason === "community") return "community";
  return "lowres";
}
const statusText = { official: "Official", community: "Community", lowres: "Low-res", manual: "Your pick" };

function thumbOf(art) {
  const f = art?.faces?.[0];
  return f ? thumbUrl(f.thumb || f.small || f.url) : null;
}

const tiles = new Map(); // uid -> { html, el }: tiles are kept and only rebuilt when they change

function tileHtml(c) {
  const status = cardStatus(c);
  const art = c.faces[0];
  const thumb = thumbOf(art);
  const src = art ? `${art.dpi} DPI · ${esc(art.source === "official" ? art.subtitle : art.subtitle || "MPCFill")}` : "No art found";
  const img = thumb
    ? `<span class="art-clip${art.bleed ? " bleed" : ""}"><img src="${esc(thumb)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer"></span>`
    : `<span class="placeholder">${esc(c.name)}</span>`;
  return `<li class="tile" data-status="${status}" data-uid="${c.uid}">
      <button class="tile-art" type="button" data-pick="${c.uid}" aria-label="Change art for ${esc(c.name)}">
        ${img}${c.faces.length > 1 ? `<span class="flip">2 faces</span>` : ""}
      </button>
      <div class="tile-meta">
        <div class="tile-name" title="${esc(c.name)}">${esc(c.name)}</div>
        <div class="tile-src"><span class="flag">${statusText[status]}</span><span class="from" title="${src}">${src}</span></div>
        <div class="tile-ctrl">
          <span class="qty"><button type="button" data-dec="${c.uid}" aria-label="One fewer">−</button><span data-qty></span><button type="button" data-inc="${c.uid}" aria-label="One more">+</button></span>
          <button class="remove" type="button" data-rm="${c.uid}">Remove</button>
        </div>
      </div>
    </li>`;
}

function tileFor(c) {
  const html = tileHtml(c);
  let t = tiles.get(c.uid);
  if (t?.html !== html) {
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    t = { html, el: tpl.content.firstElementChild };
    tiles.set(c.uid, t);
  }
  $("[data-qty]", t.el).textContent = c.qty;
  return t.el;
}

function renderGrid() {
  const cards = state.project.cards;
  const total = cards.reduce((n, c) => n + Number(c.qty || 0), 0);
  const review = cards.filter((c) => ["community", "lowres"].includes(cardStatus(c))).length;
  $("#counts").innerHTML = `${plural(total, "card")}<small>${cards.length} unique${review ? ` · ${review} to check` : ""}</small>`;
  $("#matEmpty").hidden = cards.length > 0;
  $("#generate").disabled = !cards.length || $("#generate").dataset.busy === "1";
  const shown = state.filter === "review" ? cards.filter((c) => ["community", "lowres"].includes(cardStatus(c))) : cards;
  updateBackHint();
  // Change only what differs, so images and keyboard focus stay put.
  const want = shown.map(tileFor);
  const keep = new Set(want);
  const grid = $("#grid");
  for (const el of [...grid.children]) if (!keep.has(el)) el.remove();
  want.forEach((el, i) => { if (grid.children[i] !== el) grid.insertBefore(el, grid.children[i] || null); });
  const uids = new Set(cards.map((c) => c.uid));
  for (const uid of tiles.keys()) if (!uids.has(uid)) tiles.delete(uid);
}

$("#grid").addEventListener("click", (e) => {
  const t = e.target.closest("[data-pick],[data-inc],[data-dec],[data-rm]");
  if (!t) return;
  const cards = state.project.cards;
  const uid = t.dataset.pick || t.dataset.inc || t.dataset.dec || t.dataset.rm;
  const card = cards.find((c) => c.uid === uid);
  if (!card) return;
  if (t.dataset.pick) return openPicker(card);
  if (t.dataset.inc) card.qty += 1;
  if (t.dataset.dec) card.qty = Math.max(1, card.qty - 1);
  if (t.dataset.rm) state.project.cards = cards.filter((c) => c !== card);
  renderGrid();
  scheduleSave();
});

$$(".filters .chip").forEach((b) => b.addEventListener("click", () => {
  state.filter = b.dataset.filter;
  $$(".filters .chip").forEach((x) => x.classList.toggle("on", x === b));
  renderGrid();
}));

// ---------- art picker
const picker = $("#picker");
let pick = null; // { card, data, face, shown }

async function openPicker(card) {
  const mine = pick = { card, data: null, face: 0, shownComm: 48, shownOff: 48 };
  $("#pickerTitle").textContent = card.name;
  $("#pickerSub").textContent = "Official printings come from Scryfall; community art from MPCFill. DPI is measured at card size.";
  renderFaceTabs();
  $("#pickerBody").innerHTML = `<p class="loading">Loading every printing…</p>`;
  picker.showModal();
  try {
    const faces = card.face_names.join("||");
    const url = `/api/arts?oracle_id=${encodeURIComponent(card.oracle_id || "")}&faces=${encodeURIComponent(faces)}&token=${card.token ? "true" : "false"}&source=`;
    // Official printings show as soon as they are there; community art, which is slower, follows.
    const community = api(url + "community").catch((e) => ({ community: [], error: e.message }));
    const { official } = await api(url + "official");
    if (pick !== mine) return;
    mine.data = { official, community: null };
    renderPicker();
    const late = await community;
    if (pick !== mine) return;
    mine.data.community = late.community;
    mine.data.communityError = late.error;
    const body = $("#pickerBody"), top = body.scrollTop;
    renderPicker();
    body.scrollTop = top;
  } catch (e) {
    if (pick !== mine) return;
    $("#pickerBody").innerHTML = `<p class="loading">Could not load art: ${esc(e.message)}</p>`;
  }
}

function renderFaceTabs() {
  const names = pick.card.face_names;
  const tabs = $("#faceTabs");
  tabs.hidden = names.length < 2;
  tabs.innerHTML = names.map((n, i) =>
    `<button type="button" role="tab" aria-selected="${i === pick.face}" data-face="${i}">${i ? "Back" : "Front"}: ${esc(n)}</button>`).join("");
}
$("#faceTabs").addEventListener("click", (e) => {
  const b = e.target.closest("[data-face]");
  if (!b) return;
  pick.face = Number(b.dataset.face);
  pick.shownComm = 48;
  renderFaceTabs();
  renderPicker();
});

function recommendedId(data, face) {
  const off = data.official[0];
  if (off && off.highres) return off.id;
  const comm = data.community?.[face]?.[0];
  if (comm && comm.highres) return comm.id;
  return off?.id || comm?.id;
}

function optionHtml(o, faceIdx, selectedId, recId) {
  const f = o.faces[Math.min(faceIdx, o.faces.length - 1)] || o.faces[0];
  const thumb = thumbUrl(f.thumb || f.small || f.url);
  const sel = selectedId === o.id;
  const tagLine = [o.subtitle, ...(o.tags || [])].filter(Boolean).join(", ");
  return `<li><button type="button" class="opt ${o.bleed ? "bleed" : ""}" aria-pressed="${sel}" data-opt="${esc(o.id)}">
    <span class="opt-img">
      <img src="${esc(thumb)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer">
      <span class="dpi ${o.highres ? "hi" : ""}">${o.dpi} DPI</span>
      ${o.id === recId ? `<span class="rec">Recommended</span>` : ""}
    </span>
    <span class="opt-meta"><b>${esc(o.title)}</b><span>${esc(tagLine)}</span>${o.artist ? `<span>${esc(o.artist)}</span>` : ""}</span>
  </button></li>`;
}

function renderPicker() {
  const { data, card, face } = pick;
  if (!data) return;
  const selectedId = card.faces[face]?.id;
  const recId = recommendedId(data, face);
  const off = data.official.filter((o) => face === 0 || o.faces.length > 1);
  const comm = data.community?.[face] || [];
  const commNote = !data.community ? "Searching MPCFill…"
    : data.communityError ? `Could not load community art: ${esc(data.communityError)}`
    : comm.length ? `${plural(comm.length, "version")} from MPCFill, ${comm.filter((o) => o.highres).length} high DPI. Sorted by DPI.`
    : "No community versions found on MPCFill.";
  const offHi = off.filter((o) => o.highres).length;
  $("#pickerBody").innerHTML = `
    <h3>Official printings</h3>
    <p class="sub">${off.length ? `${plural(off.length, "printing")}, ${offHi} with a high-res scan (≈300 DPI, upscaled with AI when printing).` : "No official image for this face."}</p>
    <ul class="options">${off.slice(0, pick.shownOff).map((o) => optionHtml(o, face, selectedId, recId)).join("")}</ul>
    ${off.length > pick.shownOff ? `<button class="btn show-more" type="button" data-more="off">Show all ${off.length}</button>` : ""}
    <h3>Community art</h3>
    <p class="sub">${commNote}</p>
    <ul class="options">${comm.slice(0, pick.shownComm).map((o) => optionHtml(o, 0, selectedId, recId)).join("")}</ul>
    ${comm.length > pick.shownComm ? `<button class="btn show-more" type="button" data-more="comm">Show all ${comm.length}</button>` : ""}`;
}

$("#pickerBody").addEventListener("click", (e) => {
  const more = e.target.closest("[data-more]");
  if (more) {
    if (more.dataset.more === "off") pick.shownOff = Infinity; else pick.shownComm = Infinity;
    return renderPicker();
  }
  const b = e.target.closest("[data-opt]");
  if (!b) return;
  const { data, card, face } = pick;
  const id = b.dataset.opt;
  const off = data.official.find((o) => o.id === id);
  const recId = recommendedId(data, face);
  if (off) {
    // One printing covers every face of a double-faced card.
    card.faces = card.face_names.map((_, i) => ({ ...off, faces: [off.faces[Math.min(i, off.faces.length - 1)]], face_index: i }));
    if (card.face_names.length > 1) toast("Both faces now use this printing.");
  } else {
    const comm = (data.community?.[face] || []).find((o) => o.id === id);
    if (!comm) return;
    card.faces[face] = comm;
  }
  card.manual = id !== recId;
  card.reason = card.faces[0]?.source === "official" ? (card.faces[0].highres ? "official" : "lowres")
    : card.faces[0]?.highres ? "community" : "lowres";
  $$("#pickerBody [data-opt]").forEach((x) => x.setAttribute("aria-pressed", x.dataset.opt === id));
  renderGrid();
  scheduleSave();
});

// ---------- PDFs
function renderPdfs() {
  const pdfs = [...(state.project.pdfs || [])].reverse();
  $("#pdfEmpty").hidden = pdfs.length > 0;
  $("#pdfList").innerHTML = pdfs.map((p) => {
    const url = `/api/projects/${state.project.id}/pdfs/${encodeURIComponent(p.file)}`;
    return `<li>
      <span class="when">${fmtDate(p.created)}</span>
      <span class="what">${esc(p.template)} · reg ${esc(p.registration)} · ${p.ppi} DPI · ${plural(p.cards, "card")} · ${fmtSize(p.size)}</span>
      <span class="acts">
        <a class="btn small" href="${url}" target="_blank">Open</a>
        <a class="btn small" href="${url}?download=true" aria-label="Download">Save</a>
        <button class="btn small danger" type="button" data-delpdf="${esc(p.file)}" aria-label="Delete PDF">×</button>
      </span>
    </li>`;
  }).join("");
}
$("#pdfList").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-delpdf]");
  if (!b || !confirm("Delete this PDF?")) return;
  const saved = await api(`/api/projects/${state.project.id}/pdfs/${encodeURIComponent(b.dataset.delpdf)}`, { method: "DELETE" });
  state.project.pdfs = saved.pdfs;
  renderPdfs();
});

// The PDF is made in this page, so a job ends when the tab closes.
function showJob() {
  const j = state.job;
  const here = j && state.project?.id === j.pid;
  const busy = j?.status === "running";
  const b = $("#generate");
  b.dataset.busy = busy ? "1" : "";
  b.disabled = busy || !state.project?.cards.length;
  b.textContent = busy ? "Generating…" : "Generate PDF";
  $("#jobBox").hidden = !here || j.status === "hidden";
  if (!here) return;
  $("#jobBox").classList.toggle("error", j.status === "error");
  $("#jobMsg").textContent = j.message;
  $("#jobBar").style.width = `${Math.round(j.progress * 100)}%`;
  $("#jobLog").textContent = j.log.join("\n");
}

$("#generate").addEventListener("click", async () => {
  if (state.job?.status === "running") return;
  const pid = state.project.id;
  const job = state.job = { pid, status: "running", message: "Starting", progress: 0, log: [] };
  clearTimeout(state.aheadTimer);
  showJob();
  try {
    await saveNow();
    clearTimeout(state.aheadTimer);
    const record = await render.generate(pid, ({ message, progress, line }) => {
      if (message) job.message = message;
      if (progress !== undefined) job.progress = progress;
      if (line || message) job.log.push(line || message);
      showJob();
    });
    Object.assign(job, { status: "done", message: "PDF ready", progress: 1 });
    if (state.project?.id === pid) {
      (state.project.pdfs ||= []).push(record);
      renderPdfs();
    }
    toast("PDF ready");
    setTimeout(() => { if (state.job === job) { job.status = "hidden"; showJob(); } }, 2500);
  } catch (e) {
    Object.assign(job, { status: "error", message: `Generation failed: ${e.message}` });
  }
  showJob();
});
window.addEventListener("beforeunload", (e) => { if (state.job?.status === "running") e.preventDefault(); });

/** Once the project has been left alone for a moment, get its art ready for printing. */
function scheduleAhead() {
  render.stopAhead();
  clearTimeout(state.aheadTimer);
  const p = state.project;
  if (!p?.cards.length || state.job?.status === "running") return;
  state.aheadTimer = setTimeout(() => render.prepareAhead(p.id), 2500);
}

route();
