// Makes PDFs in the browser: art-worker.js prepares the images, layout-worker.js runs
// silhouette-card-maker. The server only says what to print (/plan), hands out the original
// images and stores the finished PDF.
const CACHE = "prepared-art-1", CACHE_MAX = 600;

export async function hasGpu() {
  return !!(await navigator.gpu?.requestAdapter().catch(() => null));
}

// ---------------------------------------------------------------- art
const idle = [], waiting = [];
let started = 0, nextId = 1;
const MAX_WORKERS = Math.min(4, Math.max(1, (navigator.hardwareConcurrency || 4) >> 1));

function acquire() {
  if (idle.length) return Promise.resolve(idle.pop());
  if (started < MAX_WORKERS) { started++; return Promise.resolve(new Worker("art-worker.js", { type: "module" })); }
  return new Promise((r) => waiting.push(r));
}
function giveBack(w) { const next = waiting.shift(); if (next) next(w); else idle.push(w); }

async function runArt(msg) {
  const w = await acquire();
  try {
    return await new Promise((resolve, reject) => {
      const id = nextId++;
      w.onmessage = ({ data }) => { if (data.id === id) data.error ? reject(new Error(data.error)) : resolve(data.blob); };
      w.onerror = (e) => reject(new Error(e.message || "the image worker stopped"));
      w.postMessage({ ...msg, id });
    });
  } finally { giveBack(w); }
}

/** Stop idle workers, which frees the graphics memory they hold. */
export function rest() {
  while (idle.length) { idle.pop().terminate(); started--; }
}

// Browsers open six connections per site; five for art leaves one for the rest of the page.
let free = 5;
const queued = [];
async function download(url) {
  if (free) free--; else await new Promise((r) => queued.push(r));
  try {
    const r = await fetch(url);
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `download failed (HTTP ${r.status})`);
    return await r.blob();
  } finally { const next = queued.shift(); if (next) next(); else free++; }
}

const inflight = new Map();

/** Print-ready JPEG for one face; cached by the browser, and shared by simultaneous callers. */
function prepare(art, plan) {
  const key = `/prepared?${new URLSearchParams({ src: art.source, t: plan.target.join("x"), up: plan.upscale ? 1 : 0 })}`;
  if (!inflight.has(key)) {
    inflight.set(key, (async () => {
      const cache = await self.caches?.open(CACHE); // browsers offer it on HTTPS and localhost only
      const hit = await cache?.match(key);
      if (hit) return hit.blob();
      const blob = await runArt({ file: await download(art.source), community: art.community, target: plan.target, doUpscale: plan.upscale });
      await cache?.put(key, new Response(blob)).catch(() => {}); // a full disk only costs the cache
      return blob;
    })().finally(() => inflight.delete(key)));
  }
  return inflight.get(key);
}

async function prune() {
  if (!self.caches) return;
  const cache = await caches.open(CACHE);
  const keys = await cache.keys(); // oldest first
  await Promise.all(keys.slice(0, Math.max(0, keys.length - CACHE_MAX)).map((k) => cache.delete(k)));
}

async function getPlan(projectId) {
  const r = await fetch(`/api/projects/${projectId}/plan`);
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
  return r.json();
}

const artsOf = (plan) => {
  const all = new Map();
  for (const c of plan.cards) for (const a of [c.front, c.second]) if (a) all.set(a.source, a);
  if (plan.back) all.set(plan.back.source, plan.back);
  return [...all.values()];
};

let aheadRun = 0;
/** Prepare a project's art while the user is still choosing, so that making the PDF is quick. */
export async function prepareAhead(projectId) {
  if (!self.caches) return;
  const run = ++aheadRun;
  try {
    const plan = await getPlan(projectId);
    await Promise.all(artsOf(plan).map(async (a, i, all) => {
      // Queue in step with the workers, so a newer run can take over soon.
      for (let k = 0; i >= MAX_WORKERS && k < 600 && run === aheadRun && inflight.size >= MAX_WORKERS * 2; k++) {
        await new Promise((r) => setTimeout(r, 100));
      }
      if (run === aheadRun) await prepare(a, plan).catch(() => {}); // the real run reports failures
    }));
    if (run === aheadRun) { await prune(); rest(); }
  } catch { /* only a head start */ }
}
export function stopAhead() { aheadRun++; }

// ---------------------------------------------------------------- PDF
let spare = null; // a layout worker that has already loaded Python
export function warmUp() { spare ||= new Worker("layout-worker.js", { type: "module" }); }

/** Make the project's PDF and store it with the project. `report({message, progress, line})`. */
export async function generate(projectId, report) {
  stopAhead();
  warmUp(); // loads while the art is prepared
  const layout = spare;
  spare = null;
  try {
    const plan = await getPlan(projectId);
    for (const name of plan.skipped) report({ line: `Skipped ${name}: no art selected` });
    const arts = artsOf(plan), blobs = new Map();
    await Promise.all(arts.map(async (a) => {
      try { blobs.set(a.source, await prepare(a, plan)); }
      catch (e) { throw new Error(`Could not prepare the art for ${a.label}: ${e.message}`); }
      report({ message: `Prepared art ${blobs.size} of ${arts.length} (${a.label})`, progress: (blobs.size / arts.length) * 0.6 });
    }));
    rest();
    report({ message: "Laying out pages with silhouette-card-maker", progress: 0.6 });
    const pdf = await new Promise((resolve, reject) => {
      layout.onerror = (e) => reject(new Error(e.message || "The PDF engine stopped."));
      layout.onmessage = ({ data }) => {
        if (data.error) reject(new Error(data.error));
        else if (data.pdf) resolve(data.pdf);
        else if (data.line) {
          const m = /^Image (\d+):/.exec(data.line);
          report(m ? { message: `Laying out card ${m[1]} of ${plan.cards.length}`, progress: 0.6 + 0.35 * (m[1] / plan.cards.length), line: data.line }
            : { line: data.line });
        }
      };
      layout.postMessage({
        args: plan.args,
        fronts: plan.cards.map((c) => [c.file, blobs.get(c.front.source)]),
        seconds: plan.cards.filter((c) => c.second).map((c) => [c.file, blobs.get(c.second.source)]),
        back: plan.back && blobs.get(plan.back.source),
      });
    });
    report({ message: "Saving the PDF", progress: 0.97 });
    const r = await fetch(`/api/projects/${projectId}/pdfs?${new URLSearchParams(plan.record)}`, {
      method: "POST", headers: { "Content-Type": "application/pdf" }, body: pdf });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
    return await r.json();
  } finally {
    layout.terminate();
  }
}
