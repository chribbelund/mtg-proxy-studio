// Makes one card face print-ready: decode, trim the bleed, AI-upscale on the graphics card,
// scale to the exact print size.
const SCALE = 4, TILE = 256, PAD = 12, SIDE = TILE + 2 * PAD;
const CARD_IN = [2.5, 3.5], MPC_BLEED_IN = [2.72, 3.7];

let session; // { ort, run }, created when the first image needs upscaling

async function getSession() {
  const ort = await import("/vendor/ort/ort.webgpu.bundle.min.mjs");
  ort.env.wasm.wasmPaths = new URL("/vendor/ort/", import.meta.url).href;
  ort.env.wasm.numThreads = 1;
  ort.env.logLevel = "error";
  const gpu = await navigator.gpu?.requestAdapter().catch(() => null);
  const s = await ort.InferenceSession.create(new URL("/vendor/upscaler.onnx", import.meta.url).href, { executionProviders: [gpu ? "webgpu" : "wasm"] });
  return { ort, s };
}

/** RGBA pixels of the source image, cropped to the card. */
async function decode(blob, community) {
  const bmp = await createImageBitmap(blob, { colorSpaceConversion: "none", premultiplyAlpha: "none" });
  let { width: w, height: h } = bmp, x = 0, y = 0;
  const ratio = w / h;
  if (community && ratio >= 0.7 && ratio <= 0.76) {
    const cw = Math.round((w * CARD_IN[0]) / MPC_BLEED_IN[0]), ch = Math.round((h * CARD_IN[1]) / MPC_BLEED_IN[1]);
    x = Math.floor((w - cw) / 2); y = Math.floor((h - ch) / 2); w = cw; h = ch;
  }
  const ctx = new OffscreenCanvas(w, h).getContext("2d", { willReadFrequently: true });
  ctx.drawImage(bmp, -x, -y);
  bmp.close();
  const img = ctx.getImageData(0, 0, w, h);
  fillCorners(img);
  return img;
}

/** Fill Scryfall's transparent rounded corners with the card's border colour. */
function fillCorners({ data, width: w, height: h }) {
  if (data[3] === 255 && data[w * 4 - 1] === 255) return;
  const px = (x, y) => data.subarray((y * w + x) * 4, (y * w + x) * 4 + 4);
  const mid = [[w >> 1, 3], [w >> 1, h - 4], [3, h >> 1], [w - 4, h >> 1]].map(([x, y]) => [...px(x, y)]);
  const opaque = mid.filter((p) => p[3] > 200);
  const color = [0, 1, 2].map((i) => opaque.length ? opaque.map((p) => p[i]).sort((a, b) => a - b)[opaque.length >> 1] : 0);
  for (let i = 0; i < data.length; i += 4) {
    const a = data[i + 3];
    if (a === 255) continue;
    for (let c = 0; c < 3; c++) data[i + c] = (data[i + c] * a + color[c] * (255 - a)) / 255;
    data[i + 3] = 255;
  }
}

async function upscale(img) {
  session ||= getSession();
  const { ort, s } = await session;
  const { data, width: w, height: h } = img;
  const out = { width: w * SCALE, height: h * SCALE, data: new Uint8ClampedArray(w * h * SCALE * SCALE * 4).fill(255) };
  const n = SIDE * SIDE, outSide = SIDE * SCALE, edge = PAD * SCALE, m = outSide * outSide;
  for (let ty = 0; ty < h; ty += TILE) {
    for (let tx = 0; tx < w; tx += TILE) {
      const input = new Float32Array(3 * n);
      for (let y = 0, i = 0; y < SIDE; y++) {
        const row = Math.min(Math.max(ty - PAD + y, 0), h - 1) * w;
        for (let x = 0; x < SIDE; x++, i++) {
          const p = (row + Math.min(Math.max(tx - PAD + x, 0), w - 1)) * 4;
          input[i] = data[p] / 255; input[n + i] = data[p + 1] / 255; input[2 * n + i] = data[p + 2] / 255;
        }
      }
      const tensor = new ort.Tensor("float32", input, [1, 3, SIDE, SIDE]);
      const { output } = await s.run({ input: tensor });
      const res = output.data;
      const th = Math.min(TILE, h - ty) * SCALE, tw = Math.min(TILE, w - tx) * SCALE;
      for (let y = 0; y < th; y++) {
        let p = ((ty * SCALE + y) * out.width + tx * SCALE) * 4, i = (edge + y) * outSide + edge;
        for (let x = 0; x < tw; x++, i++, p += 4) {
          out.data[p] = res[i] * 255; out.data[p + 1] = res[m + i] * 255; out.data[p + 2] = res[2 * m + i] * 255;
        }
      }
      output.dispose();
    }
  }
  return out;
}

/** Lanczos weights for one axis, sampling [from, from + span) of the source (as Pillow does). */
function weights(from, span, size, limit) {
  const scale = span / size, fs = Math.max(scale, 1), support = 3 * fs;
  const sinc = (v) => (v === 0 ? 1 : Math.sin(Math.PI * v) / (Math.PI * v));
  const taps = Math.ceil(support) * 2 + 1;
  const start = new Int32Array(size), count = new Int32Array(size), w = new Float32Array(size * taps);
  for (let i = 0; i < size; i++) {
    const center = from + (i + 0.5) * scale;
    const a = Math.max(Math.floor(center - support + 0.5), 0), b = Math.min(Math.floor(center + support + 0.5), limit);
    let sum = 0;
    for (let k = a; k < b; k++) {
      const v = (k + 0.5 - center) / fs;
      sum += w[i * taps + k - a] = Math.abs(v) < 3 ? sinc(v) * sinc(v / 3) : 0;
    }
    for (let k = 0; k < b - a; k++) w[i * taps + k] /= sum;
    start[i] = a; count[i] = b - a;
  }
  return { taps, start, count, w };
}

/** Cover tw x th, centred, without distortion (Pillow's ImageOps.fit with LANCZOS). */
function fit(img, tw, th) {
  const { data, width: w, height: h } = img;
  if (w === tw && h === th) return new ImageData(data, w, h);
  let cw = w, ch = h;
  if (w / h > tw / th) cw = (tw / th) * h; else ch = w / (tw / th);
  const hx = weights((w - cw) / 2, cw, tw, w), vy = weights((h - ch) / 2, ch, th, h);
  const mid = new Uint8ClampedArray(tw * h * 4);
  for (let y = 0; y < h; y++) {
    for (let x = 0, q = y * tw * 4; x < tw; x++, q += 4) {
      let r = 0, g = 0, b = 0, p = (y * w + hx.start[x]) * 4;
      for (let k = x * hx.taps, e = k + hx.count[x]; k < e; k++, p += 4) {
        const f = hx.w[k]; r += data[p] * f; g += data[p + 1] * f; b += data[p + 2] * f;
      }
      mid[q] = r; mid[q + 1] = g; mid[q + 2] = b;
    }
  }
  const out = new Uint8ClampedArray(tw * th * 4);
  const row = new Float32Array(tw * 3);
  for (let y = 0; y < th; y++) {
    row.fill(0);
    for (let k = 0; k < vy.count[y]; k++) {
      const f = vy.w[y * vy.taps + k];
      for (let x = 0, p = (vy.start[y] + k) * tw * 4, q = 0; x < tw; x++, p += 4, q += 3) {
        row[q] += mid[p] * f; row[q + 1] += mid[p + 1] * f; row[q + 2] += mid[p + 2] * f;
      }
    }
    for (let x = 0, p = y * tw * 4, q = 0; x < tw; x++, p += 4, q += 3) {
      out[p] = row[q]; out[p + 1] = row[q + 1]; out[p + 2] = row[q + 2]; out[p + 3] = 255;
    }
  }
  return new ImageData(out, tw, th);
}

self.onmessage = async ({ data: { id, file, community, target: [tw, th], doUpscale } }) => {
  try {
    let img = await decode(file, community);
    if (doUpscale && img.width < tw * 0.92) img = await upscale(img);
    const done = fit(img, tw, th);
    const canvas = new OffscreenCanvas(tw, th);
    canvas.getContext("2d").putImageData(done, 0, 0);
    // Quality 1 keeps full colour resolution; anything lower halves it.
    self.postMessage({ id, blob: await canvas.convertToBlob({ type: "image/jpeg", quality: 1 }) });
  } catch (e) {
    self.postMessage({ id, error: e.message || String(e) });
  }
};
