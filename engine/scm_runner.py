"""Run silhouette-card-maker's create_pdf.py with less memory and less repeated work.

This runs in the browser, in Pyodide; web/layout-worker.js starts it. silhouette-card-maker's
files are not modified. This wrapper replaces three of its helpers at run time, and the
printed pages stay pixel-identical:

* Finished pages are compressed and written to disk straight away. create_pdf.py otherwise
  holds every page uncompressed (~100 MB per A4 page at 600 DPI) until the end.
* A back page that shows only the common card back is drawn once and reused. The PDF stores
  it once too, which makes files with many sheets a lot smaller.
* Card bleed is drawn with one paste per edge instead of one per pixel.

Outside a browser it writes --output_path as usual: python scm_runner.py <create_pdf.py arguments>
"""
import os
import runpy
import sys
import tempfile

scm_dir = os.environ.get("SCM_DIR", "/opt/scm")
sys.path.insert(0, scm_dir)
os.chdir(scm_dir)

import utilities  # noqa: E402  (silhouette-card-maker's module)
from enums import Orientation  # noqa: E402
from PIL import Image  # noqa: E402

args = sys.argv[1:]
quality = int(args[args.index("--quality") + 1]) if "--quality" in args else 100
spool = tempfile.mkdtemp(prefix="pages-")
_backs: dict[int, "StoredPage"] = {}  # cards on the sheet -> finished common back page
_drawn_back: int | None = None        # set while the current sheet's back is the common one


class StoredPage:
    """Stands in for a page image in create_pdf.py's page list; the pixels are on disk."""

    def __init__(self, image: Image.Image, name: str):
        self.width, self.height = image.size
        self.path = os.path.join(spool, name)
        (image if image.mode == "RGB" else image.convert("RGB")).save(
            self.path, "JPEG", quality=quality, subsampling=0)
        release(image)

    def save(self, output_path, append_images=(), resolution=72.0, **_kw) -> None:
        write_pdf(output_path, [self, *append_images], resolution)


class BrowserFile:
    """Passes the PDF to the page piece by piece, so it never exists in Python's memory."""

    def __init__(self):
        self._small, self._at = bytearray(), 0

    def tell(self) -> int:
        return self._at

    def write(self, data: bytes) -> None:
        self._at += len(data)
        self._small += data
        if len(self._small) > 1 << 20:
            self._flush()

    def _flush(self) -> None:
        import js
        from pyodide.ffi import to_js
        js.pdfWrite(to_js(self._small))
        self._small = bytearray()

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self._flush()


def write_pdf(output_path: str, pages: list[StoredPage], resolution: float) -> None:
    """One full-page JPEG per page, laid out as Pillow does; repeated pages share one image."""
    offsets: dict[int, int] = {}
    images: dict[str, int] = {}
    kids: list[int] = []
    next_id = 3  # 1 is the catalog, 2 the page tree

    with BrowserFile() if sys.platform == "emscripten" else open(output_path, "wb") as f:
        def obj(num: int, head: bytes, stream: bytes | None = None) -> None:
            offsets[num] = f.tell()
            f.write(b"%d 0 obj\n%s\n" % (num, head))
            if stream is not None:
                f.write(b"stream\n")
                f.write(stream)
                f.write(b"\nendstream\n")
            f.write(b"endobj\n")

        f.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        for p in pages:
            if p.path not in images:
                with open(p.path, "rb") as src:
                    data = src.read()
                os.remove(p.path)
                obj(next_id, b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceRGB "
                             b"/BitsPerComponent 8 /Filter /DCTDecode /Length %d >>"
                    % (p.width, p.height, len(data)), data)
                images[p.path] = next_id
                next_id += 1
            w, h = p.width * 72.0 / resolution, p.height * 72.0 / resolution
            content = b"q %f 0 0 %f 0 0 cm /image Do Q" % (w, h)
            obj(next_id, b"<< /Length %d >>" % len(content), content)
            obj(next_id + 1, b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %f %f] /Contents %d 0 R "
                             b"/Resources << /XObject << /image %d 0 R >> >> >>"
                % (w, h, next_id, images[p.path]))
            kids.append(next_id + 1)
            next_id += 2
        obj(2, b"<< /Type /Pages /Count %d /Kids [%s] >>" % (len(kids), b" ".join(b"%d 0 R" % k for k in kids)))
        obj(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        xref = f.tell()
        f.write(b"xref\n0 %d\n0000000000 65535 f \n" % next_id)
        for n in range(1, next_id):
            f.write(b"%010d 00000 n \n" % offsets[n])
        f.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (next_id, xref))


_draw_card_layout = utilities.draw_card_layout
_add_front_back_pages = utilities.add_front_back_pages


def release(image: Image.Image) -> None:
    """Free an image's pixels now, even though create_pdf.py still has a reference to it."""
    image.im = Image.core.new("L", (1, 1))


class PageToLabel:
    """Front page for add_front_back_pages, which rotates it before and after writing the
    label. Frees the source of each rotation so only one extra copy exists at a time."""

    def __init__(self, image: Image.Image):
        self._image = image

    def rotate(self, angle, expand=False):
        turned = self._image.rotate(angle, expand=expand)
        release(self._image)
        return turned


def draw_card_layout(card_images, single_back_image, base_image, *rest, flip, **kw):
    global _drawn_back
    if flip:
        plain = single_back_image is not None and all(c is single_back_image for c in card_images)
        _drawn_back = len(card_images) if plain else None
        if _drawn_back in _backs:
            release(base_image)  # this exact page is already on disk
            return
    _draw_card_layout(card_images, single_back_image, base_image, *rest, flip=flip, **kw)
    for c in card_images:
        if c is not None and c is not single_back_image:
            release(c)  # each front or double-faced back is drawn once


def add_front_back_pages(front_page, back_page, pages, page_width, page_height, ppi_ratio, template,
                         only_fronts, label, orientation, *rest, **kw):
    first = len(pages)
    portrait = orientation == Orientation.PORTRAIT
    back = None
    if only_fronts:
        release(back_page)
    else:
        back = _backs.get(_drawn_back) if _drawn_back is not None else None
        if back is None:
            page = back_page
            if portrait:  # as the original does, so every PDF page is landscape
                page = back_page.rotate(90, expand=True)
                release(back_page)
            back = StoredPage(page, f"{first + 1:04d}.jpg")
            if _drawn_back is not None:
                _backs[_drawn_back] = back
    done: list = list(pages)  # the sheet number in the label is derived from its length
    _add_front_back_pages(front_page if portrait else PageToLabel(front_page), Image.new("RGB", (1, 1)), done,
                          page_width, page_height, ppi_ratio, template, only_fronts, label, orientation, *rest, **kw)
    if portrait:
        release(front_page)
    front = StoredPage(done[first], f"{first:04d}.jpg")
    pages.extend([front] if only_fronts else [front, back])
    print(f"Page {len(pages)} done", flush=True)


def draw_card_with_bleed(card_image, base_image, x, y, print_bleed, extra_bleed=(0, 0, 0, 0)):
    bleed_w, bleed_h = print_bleed
    top, right, bottom, left = (bleed_h + extra_bleed[0], bleed_w + extra_bleed[1],
                                bleed_h + extra_bleed[2], bleed_w + extra_bleed[3])
    w, h = card_image.size
    base_image.paste(card_image, (x, y))

    def stretch(box, size, pos):
        if size[0] > 0 and size[1] > 0:
            base_image.paste(card_image.crop(box).resize(size, Image.Resampling.NEAREST), pos)

    stretch((0, 0, w, 1), (w, top), (x, y - top))
    stretch((0, h - 1, w, h), (w, bottom), (x, y + h))
    stretch((0, 0, 1, h), (left, h), (x - left, y))
    stretch((w - 1, 0, w, h), (right, h), (x + w, y))
    stretch((0, 0, 1, 1), (left, top), (x - left, y - top))
    stretch((w - 1, 0, w, 1), (right, top), (x + w, y - top))
    stretch((0, h - 1, 1, h), (left, bottom), (x - left, y + h))
    stretch((w - 1, h - 1, w, h), (right, bottom), (x + w, y + h))
    return base_image


utilities.draw_card_layout = draw_card_layout
utilities.add_front_back_pages = add_front_back_pages
utilities.draw_card_with_bleed = draw_card_with_bleed

sys.argv = ["create_pdf.py", *args]
runpy.run_path(os.path.join(scm_dir, "create_pdf.py"), run_name="__main__")
