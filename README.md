# MTG Proxy Studio

A local web app for laying out Magic: The Gathering proxies for Silhouette cutting machines.
Paste a decklist, an Archidekt link or a Moxfield link, or search for cards. The app picks the art and upscales it.

The PDFs are built by **[silhouette-card-maker](https://github.com/Alan-Cha/silhouette-card-maker) by Alan Cha**.
This project is only a web front end for it: the page layout, registration marks and the Silhouette Studio
cutting templates all come from Alan's project. If this is useful to you, go star that repo. See [Credits](#credits).

## Run it

Requires Docker.

```sh
docker compose up -d --build
```

Open http://localhost:8000. Projects, PDFs and the image cache are stored in the `proxy-data` Docker volume.
The first build takes a few minutes, because it converts the upscaling model.

## How the art is chosen

1. **Official art (Scryfall) with a high-res scan.** The app prefers a regular printing from a normal set.
   It skips The List reprints, Universes Beyond printings, promos and digital-only cards.
2. If no official printing has a high-res scan, it takes the **community art (MPCFill) with the highest DPI**.
3. If neither is high-res, it takes the image with the most pixels and marks the card as low resolution.

Each card on the mat has corner marks that show where its art came from:
white means official, amber means community, red means low-res, and blue means you picked it.
Use **Needs a look** to see only the amber and red cards. Click a card to open every printing and community version, with the DPI of each.

If you write a printing in the decklist, as in `1 Sol Ring (C21) 263`, or the Archidekt or Moxfield deck sets one,
the app uses that printing when it has a high-res scan. Otherwise the rules above apply.

## Importing decks

Paste a public or unlisted deck link into the decklist box or the search box. A new project takes the deck's name.

- **Archidekt** (`https://archidekt.com/decks/123456`): a card in a category that is left out of the deck,
  such as Maybeboard, is skipped. This is how Archidekt counts the deck.
- **Moxfield** (`https://moxfield.com/decks/abc123`): commander, companion and mainboard cards are imported.
  The sideboard is included except in Commander-style formats, where it usually holds cards you are considering.
- **Pasted text:** cards under a `Maybeboard` or `Considering` heading, or under a `Tokens` heading, follow the checkboxes below.

There are two checkboxes under the decklist box. The project remembers them.

- **Include tokens** adds one copy of each token and emblem the imported cards create, using Scryfall's related-card data.
  It also includes tokens that you added to a Moxfield deck yourself.
- **Include maybeboard** also imports the Archidekt and Moxfield maybeboard, the Moxfield sideboard in Commander decks,
  and maybeboard sections in pasted text.

## Printing

- The default template is `a4-standard-borderless-v2` with `--registration 4` and 600 DPI. You can change all three for each project.
  You can download the matching `.studio3` cutting template from the sidebar.
- **AI upscaling:** Real-ESRGAN (`realesr-general-x4v3`) runs in your browser, on the graphics card.
  It only processes art that is below the print DPI, which in practice means the ≈300 DPI Scryfall scans.
  Results are cached.
- The app crops MPCFill bleed. It fills the transparent rounded corners on Scryfall images with the card's border colour.
  silhouette-card-maker then generates the print bleed.
- Double-faced cards get their back face in `double_sided/`, so the back prints behind the matching front.
- Card back: the standard Magic back, your own uploaded image, or fronts only.

### Where the work happens

Your browser does the heavy work. The server only looks up cards, downloads art, and stores projects and PDFs.
It needs about 60 MB of memory, and the compose file caps it at 256 MB.

- **Upscaling** runs on your graphics card through WebGPU. Without WebGPU it runs on the processor, also in the
  browser, which can take around a minute per card. Turn upscaling off, or use Chrome or Edge, to avoid that.
- **Page layout** runs silhouette-card-maker itself in the browser, with Python compiled to WebAssembly
  ([Pyodide](https://pyodide.org)). `engine/scm_runner.py` starts it with three of its helper functions replaced
  at run time, so finished pages leave memory straight away and a repeated card back is drawn and stored once.
  The printed pages are the same. The browser needs roughly 1 GB of memory at 600 DPI while it makes a PDF.
- **Preparing ahead:** a few seconds after each edit, the browser prepares the project's art, so "Generate PDF"
  mostly only has to lay out pages.
- **Keep the tab open** while a PDF is being made. It is saved to the project when it is done.

Original images are cached in the data volume. Above `CACHE_LIMIT_GB` (default 10), the least recently used ones are
dropped when the app starts. Print-ready art is cached by the browser. Everything the browser runs is served by the
app, so no CDN is involved.

## Hosting

The compose file binds to `127.0.0.1` only. To host it:

- Set `APP_USER` and `APP_PASSWORD` to require HTTP basic auth. Put it behind HTTPS, for example with a Caddy or Traefik reverse proxy.
- Change the port mapping, or attach the container to your proxy's network.
- Use HTTPS. Browsers offer WebGPU and the art cache only on HTTPS and on localhost.
- `PORT` sets the port inside the container. Run one replica.

## Layout

```
app/          FastAPI backend
  sources.py    Scryfall, MPCFill, Archidekt and Moxfield clients (rate-limited, cached)
  decklist.py   decklist text and deck-site parsing
  selection.py  art options and the default-choice rules
  printing.py   tells the browser what to print, and hands out the original art
  templates.py  reads the .studio3 templates and layouts.json from silhouette-card-maker
web/          static front end (no build step)
  render.js         makes PDFs: art, then layout, then upload
  art-worker.js     bleed, Real-ESRGAN (ONNX Runtime Web) and scaling
  layout-worker.js  runs silhouette-card-maker in Pyodide
engine/       the wrapper around create_pdf.py that runs in the browser
docker/       build-time helpers: Real-ESRGAN → ONNX, and the files the browser needs
```

silhouette-card-maker is pinned by commit in the `Dockerfile` (`SCM_COMMIT`). To update it, change the commit and rebuild.

## Credits

- **[silhouette-card-maker](https://github.com/Alan-Cha/silhouette-card-maker)** by [Alan Cha](https://github.com/Alan-Cha), MIT License.
  It does all the PDF generation: `create_pdf.py`, the card and paper layouts, registration marks and the `.studio3` cutting templates.
  This repository does not copy its code. The Docker build clones it at a pinned commit and leaves its files unmodified;
  `engine/scm_runner.py` replaces a few of its functions at run time to save time and memory.
  The MPCFill download endpoint and the approach to double-sided cards follow its MTG plugin.
- **[Real-ESRGAN](https://github.com/xinntao/Real-ESRGAN)** by Xintao Wang et al., BSD 3-Clause License.
  The `realesr-general-x4v3` weights are downloaded at build time. The model definition in
  `docker/export_onnx.py` is adapted from Real-ESRGAN, and its license notice is kept there.
- **[Pyodide](https://pyodide.org)** (MPL 2.0) runs Python in the browser, and
  **[ONNX Runtime Web](https://onnxruntime.ai)** (MIT License) runs the upscaling model. Both are downloaded at build time.
- **[Scryfall](https://scryfall.com)** provides card data and official card images, and **[MPCFill](https://mpcfill.com)** provides the community art search.
  **[Archidekt](https://archidekt.com)** and **[Moxfield](https://moxfield.com)** provide the deck imports.
  Please respect their rate limits and terms.

Magic: The Gathering and its card images are property of Wizards of the Coast.
This is an unofficial fan project that is not approved or endorsed by Wizards of the Coast.
Proxies are for personal, casual play. Don't sell them.

## License

MIT. See [LICENSE](LICENSE) and, for third-party software, [NOTICE.md](NOTICE.md).
