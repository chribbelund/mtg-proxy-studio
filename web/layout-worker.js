// Runs silhouette-card-maker's create_pdf.py in the browser (Python compiled to WebAssembly),
// through engine/scm_runner.py. One worker makes one PDF: WebAssembly
// memory never shrinks, so the page starts a fresh worker for each.
import { loadPyodide } from "/vendor/pyodide/pyodide.mjs";

const chunks = [];
// Called by scm_runner.write_pdf. Blobs live outside the WebAssembly memory, on disk if large.
self.pdfWrite = (view) => { chunks.push(new Blob([view.slice()])); };

const ready = (async () => {
  const get = (url) => fetch(url).then((r) => { if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`); return r; });
  const [py, packages, scm, runner] = await Promise.all([
    loadPyodide({ indexURL: "/vendor/pyodide/", env: { HOME: "/home/pyodide", MPLBACKEND: "Agg", SCM_DIR: "/scm" } }),
    get("/vendor/packages.json").then((r) => r.json()),
    get("/vendor/scm.zip").then((r) => r.arrayBuffer()),
    get("/vendor/scm_runner.py").then((r) => r.text()),
  ]);
  await py.loadPackage([...packages.names, ...packages.wheels.map((w) => `/vendor/pyodide/${w}`)], { messageCallback() {} });
  py.FS.mkdir("/scm");
  py.unpackArchive(scm, "zip", { extractDir: "/scm" });
  py.FS.writeFile("/home/pyodide/scm_runner.py", runner);
  py.runPython("import sys; sys.path.insert(0, '/scm'); import utilities"); // the slow import, ahead of time
  return py;
})();
ready.then(() => self.postMessage({ ready: true }), (e) => self.postMessage({ error: `The PDF engine did not start: ${e.message}` }));

self.onmessage = async ({ data: { args, fronts, seconds, back } }) => {
  const log = [];
  try {
    const py = await ready;
    const line = (s) => { log.push(s); self.postMessage({ line: s }); };
    py.setStdout({ batched: line });
    py.setStderr({ batched: line });
    const mount = (dir, files) => {
      py.FS.mkdir(dir);
      // Mounted, not copied: each image is read from its blob when its page is drawn.
      if (files.length) py.FS.mount(py.FS.filesystems.WORKERFS, { blobs: files.map(([name, data]) => ({ name, data })) }, dir);
    };
    mount("/front", fronts);
    mount("/double_sided", seconds);
    mount("/back", back ? [["back.jpg", back]] : []);
    py.globals.set("job_args", py.toPy([
      "--front_dir_path", "/front", "--back_dir_path", "/back", "--double_sided_dir_path", "/double_sided",
      "--output_path", "/tmp/out.pdf", ...args]));
    const code = py.runPython(`
import runpy, sys
sys.argv = ["scm_runner", *job_args]
code = 0
try:
    runpy.run_path("/home/pyodide/scm_runner.py", run_name="__main__")
except SystemExit as e:
    code = e.code or 0
code`);
    if (code) throw new Error(`create_pdf.py stopped: ${log.slice(-3).join(" ")}`);
    if (!chunks.length) throw new Error("create_pdf.py made no pages.");
    self.postMessage({ pdf: new Blob(chunks, { type: "application/pdf" }) });
  } catch (e) {
    const message = /memory/i.test(e.message) ? "The browser ran out of memory. Choose a lower print DPI." : e.message;
    self.postMessage({ error: message.trim().split("\n").slice(-2).join(" ") });
  }
};
