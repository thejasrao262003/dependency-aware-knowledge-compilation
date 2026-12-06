"""PDF text for DAKC: paragraphs, headings, and OCR for scanned pages.

A PDF stores lines placed on a page, not paragraphs. This module turns them back into
the blocks a writer meant:

* **Paragraphs.** The lines of a text block are joined, a word hyphenated across a line
  break is rejoined ("crimi-" + "nalises"), and a paragraph cut by a column, block or
  page break is joined to its continuation (the next block starts in lower case and the
  previous one did not end a sentence, in the same type size, so a footnote in between is
  passed over; or it is no further below than the document's
  usual gap and does not start a numbered paragraph or list item, as in double-spaced
  court filings, where every line is a block of its own).
* **Running headers and footers** (text in the top or bottom margin that repeats on three
  or more pages, digits aside) and bare page numbers are dropped.
* **Headings** are short blocks set in a font clearly larger than the body text. Their
  sizes give their levels, and each paragraph carries its heading path, as in Markdown.
  A document without such headings labels each paragraph with its page ("page 3").
* **OCR.** A page with no text layer but an image (a scan) is read with OCR, by
  ``[parsing] ocr`` and ``ocr_engine``:

  - ``ocr = "auto"`` (default): only pages without a text layer. ``"always"``: every
    page, ignoring the text layer. ``"off"``: never.
  - ``ocr_engine = "tesseract"`` (default): local and free. Needs the Tesseract program
    (``brew install tesseract``, ``apt install tesseract-ocr``); ``ocr_languages`` takes
    its language codes, e.g. ``"eng+hin"``. Without it, ``auto`` skips scanned pages
    and the compile report says which pages were skipped.
  - ``ocr_engine = "google"``: Google Cloud Vision (``DOCUMENT_TEXT_DETECTION``), with an
    API key from the environment variable ``google_api_key_env`` (``GOOGLE_API_KEY``).
    Page images are sent to Google; Google bills per page. Languages are detected.
  - ``ocr_engine = "apple"``: Apple's Vision framework, on macOS, through PyObjC
    (``pip install 'dakc[apple-ocr]'``). Local and free; runs on the Neural Engine. On
    pages of the Supreme Court's Navtej Singh Johar PDF scanned at 200 dpi, straight and
    2 or 4 degrees askew, its text matched the PDF's own text layer at 99.7%; Tesseract's
    at 98.9 to 99.5%. After a one-time model load it reads a page in about half a second.
    ``ocr_languages`` takes Tesseract codes ("eng+hin") or BCP 47 tags ("en-US", "hi-IN").

  OCR text is cached under the workspace's ``.dakc/ocr`` by the file's content, the page
  and the OCR settings, so a page is read once. The OCR settings, and the Tesseract
  version, are part of the parser version a build records: changing them, or installing
  Tesseract, makes the next compile read the sources again. A page that OCR fails to
  read fails the compile and nothing is committed, so no document is stored with pages
  missing.
"""

from __future__ import annotations

import base64
import functools
import json
import os
import re
import shutil
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

OCR_MODES = ("auto", "off", "always")
OCR_ENGINES = ("tesseract", "apple", "google")
GOOGLE_VISION_URL = "https://vision.googleapis.com/v1/images:annotate"
GOOGLE_BATCH = 16  # images per images:annotate request (the API's limit)
TESSERACT_INSTALL = "https://tesseract-ocr.github.io/tessdoc/Installation.html"

_MARGIN = 0.08  # top and bottom share of a page where running headers and footers live
_SCANNED_MAX_CHARS = 50  # a page with fewer characters of text, and an image, is a scan
_HEADING_RATIO = 1.2  # a heading's font is at least this much larger than the body's
_HEADING_MAX_CHARS = 150
_TERMINAL = tuple('.!?:;"\'”’)]…')
_ENDS_SENTENCE = re.compile(r"[.!?:;\"'”’)\]…]\d{0,3}\s*$")  # "…the Commission.2": a footnote mark after the end
# A block that starts a numbered paragraph or a list item: "19. ", "(a) ", "(iv) ", "• "
_NEW_ITEM = re.compile(r"^(?:\(?\d{1,3}[.)]|\(?[ivxlc]{1,6}\)|\(?[a-zA-Z]\)|[•▪◦●*\-–—])\s")
_PAGE_NUMBER = re.compile(r"^(?:page\s*)?[-–—\s]*\d+(?:\s*(?:of|/)\s*\d+)?[-–—\s]*$", re.IGNORECASE)


class OCRError(Exception):
    """OCR could not read a page that needs it. The compile fails without committing."""


@dataclass(frozen=True)
class ParseOptions:
    """``[parsing]`` in ``dakc.toml``. Only PDFs use them."""

    ocr: str = "auto"
    ocr_engine: str = "tesseract"
    ocr_languages: str = "eng"
    ocr_dpi: int = 300
    google_api_key_env: str = "GOOGLE_API_KEY"
    cache_dir: Path | None = field(default=None, compare=False)  # where OCR text is cached; None: not cached

    def __post_init__(self) -> None:
        if self.ocr not in OCR_MODES:
            raise ValueError(f"[parsing] ocr must be one of {', '.join(OCR_MODES)}, not {self.ocr!r}")
        if self.ocr_engine not in OCR_ENGINES:
            raise ValueError(f"[parsing] ocr_engine must be one of {', '.join(OCR_ENGINES)}, not {self.ocr_engine!r}")
        if not 72 <= int(self.ocr_dpi) <= 600:
            raise ValueError(f"[parsing] ocr_dpi must be between 72 and 600, not {self.ocr_dpi!r}")

    @classmethod
    def from_config(cls, table: dict[str, Any], cache_dir: Path | None = None) -> ParseOptions:
        known = {"ocr", "ocr_engine", "ocr_languages", "ocr_dpi", "google_api_key_env"}
        unknown = sorted(set(table) - known)
        if unknown:
            raise ValueError(f"unknown [parsing] option(s): {', '.join(unknown)}; known: {', '.join(sorted(known))}")
        return cls(**{k: (int(v) if k == "ocr_dpi" else str(v)) for k, v in table.items()}, cache_dir=cache_dir)

    def key(self) -> str:
        """What these settings add to the parser version a build records: a change to it
        makes the next compile read every source again."""
        if self.ocr == "off":
            return "ocr=off"
        if self.ocr_engine == "tesseract":
            return f"ocr={self.ocr}:tesseract-{tesseract_version() or 'missing'}:{self.ocr_languages}:{self.ocr_dpi}"
        if self.ocr_engine == "apple":  # Vision's models come with macOS
            return f"ocr={self.ocr}:apple-{apple_vision_version() or 'missing'}:{self.ocr_languages}:{self.ocr_dpi}"
        return f"ocr={self.ocr}:{self.ocr_engine}:{self.ocr_dpi}"


@functools.lru_cache(maxsize=1)
def tesseract_version() -> str | None:
    """The installed Tesseract's version ("5.5.2"), or None when it is not installed."""
    exe = shutil.which("tesseract")
    if exe is None:
        return None
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"tesseract\s+v?([\w.\-]+)", (out.stdout or "") + (out.stderr or ""), re.IGNORECASE)
    return m.group(1) if m else "unknown"


def apple_vision_version() -> str | None:
    """The macOS version whose Vision framework reads pages ("26.1"), or None when Vision
    cannot be used here (not macOS, or PyObjC's Vision bindings are not installed)."""
    import importlib.util
    import platform
    import sys

    if sys.platform != "darwin" or importlib.util.find_spec("Vision") is None:
        return None
    return platform.mac_ver()[0] or "unknown"


@dataclass
class _Line:
    page: int
    block: int  # the text block it belongs to, per page
    text: str
    y0: float
    y1: float
    size: float  # font size; 0 when unknown (OCR)


def parse_pdf(raw: bytes, options: ParseOptions) -> tuple[list[tuple[str, str, str]], list[str]]:
    """The blocks of a PDF as (text, kind, heading) and warnings for the compile report."""
    import pymupdf  # PyMuPDF >= 1.24

    from dakc.hashing import h

    warnings: list[str] = []
    per_page: dict[int, list[_Line]] = {}
    heights: list[float] = []
    scans: list[int] = []
    with pymupdf.open(stream=raw, filetype="pdf") as doc:
        for no, page in enumerate(doc, start=1):
            heights.append(page.rect.height)
            if options.ocr == "always" or (options.ocr == "auto" and _is_scan(page)):
                scans.append(no)
            else:
                per_page[no] = _dict_lines(page.get_text("dict", sort=True), no, sized=True)
        if scans:
            per_page.update(_ocr_pages(doc, scans, h(raw), options, warnings))
    lines = [line for no in sorted(per_page) for line in per_page[no]]
    return _blocks(_drop_running(lines, heights)), warnings


def _is_scan(page) -> bool:
    text = page.get_text("text")
    return len("".join(text.split())) < _SCANNED_MAX_CHARS and bool(page.get_images(full=False))


def _dict_lines(d: dict, page_no: int, sized: bool) -> list[_Line]:
    out: list[_Line] = []
    for bi, block in enumerate(d.get("blocks", [])):
        if block.get("type", 0) != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            text = "".join(s.get("text", "") for s in spans).strip()
            if not text:
                continue
            size = 0.0
            if sized:
                weights: Counter[float] = Counter()
                for s in spans:
                    weights[round(float(s.get("size", 0)) * 2) / 2] += len(s.get("text", "").strip())
                size = weights.most_common(1)[0][0] if weights else 0.0
            _, y0, _, y1 = line.get("bbox", (0, 0, 0, 0))
            out.append(_Line(page_no, bi, text, float(y0), float(y1), size))
    return out


# --------------------------------------------------------------------------- OCR


def _ocr_pages(doc, pages: list[int], raw_hash: str, options: ParseOptions, warnings: list[str]) -> dict[int, list[_Line]]:
    from dakc.hashing import h

    key = options.key()
    out: dict[int, list[_Line]] = {}
    todo: list[int] = []
    for no in pages:
        hit = _cache_get(options, h(f"{raw_hash}\x00{no}\x00{key}"))
        if hit is not None:
            out[no] = [_Line(no, b, t, y0, y1, 0.0) for b, t, y0, y1 in hit]
        else:
            todo.append(no)
    if not todo:
        return out
    if options.ocr_engine == "tesseract":
        if tesseract_version() is None:
            if options.ocr == "always":
                raise OCRError(f'[parsing] ocr = "always" needs Tesseract, which is not installed: see {TESSERACT_INSTALL}')
            warnings.append(f"{_pages(todo)} without a text layer (scanned) skipped: install Tesseract to read them "
                            f'with OCR ({TESSERACT_INSTALL}), or set [parsing] ocr = "off" to stop this note')
            return out
        read = {no: _tesseract(doc[no - 1], no, options) for no in todo}
    elif options.ocr_engine == "apple":
        read = {no: _apple(doc[no - 1], no, options) for no in todo}
    else:
        read = _google(doc, todo, options)
    for no, lines in read.items():
        out[no] = lines
        _cache_put(options, h(f"{raw_hash}\x00{no}\x00{key}"), [[x.block, x.text, x.y0, x.y1] for x in lines])
    return out


def _pages(nos: list[int]) -> str:
    return ("page " if len(nos) == 1 else "pages ") + ", ".join(str(n) for n in nos[:12]) + (" ..." if len(nos) > 12 else "")


def _tesseract(page, no: int, options: ParseOptions) -> list[_Line]:
    try:
        tp = page.get_textpage_ocr(language=options.ocr_languages, dpi=int(options.ocr_dpi), full=True)
        d = page.get_text("dict", textpage=tp, sort=True)
    except Exception as exc:  # PyMuPDF reports Tesseract's failures as RuntimeError and others
        raise OCRError(f"Tesseract could not read page {no}: {type(exc).__name__}: {exc}") from exc
    return _dict_lines(d, no, sized=False)


# Tesseract language codes -> Apple Vision's (BCP 47)
_APPLE_LANGUAGES = {
    "eng": "en-US", "hin": "hi-IN", "mar": "mr-IN", "fra": "fr-FR", "deu": "de-DE", "spa": "es-ES", "ita": "it-IT",
    "por": "pt-BR", "nld": "nl-NL", "swe": "sv-SE", "dan": "da-DK", "nor": "no-NO", "pol": "pl-PL", "ces": "cs-CZ",
    "tur": "tr-TR", "rus": "ru-RU", "ukr": "uk-UA", "ara": "ar-SA", "tha": "th-TH", "vie": "vi-VT", "ind": "id-ID",
    "msa": "ms-MY", "jpn": "ja-JP", "kor": "ko-KR", "chi_sim": "zh-Hans", "chi_tra": "zh-Hant",
}


def _apple(page, no: int, options: ParseOptions) -> list[_Line]:
    """One page read by Apple Vision (VNRecognizeTextRequest, accurate, with language
    correction). Vision returns lines in reading order; a line joins the block above it
    when it starts within a line's height of it and overlaps it horizontally."""
    if apple_vision_version() is None:
        raise OCRError('ocr_engine = "apple" needs macOS and PyObjC\'s Vision bindings: '
                       "pip install 'dakc[apple-ocr]'")
    import objc
    import Vision
    from Foundation import NSData

    langs = []
    for code in options.ocr_languages.split("+"):
        tag = code if "-" in code else _APPLE_LANGUAGES.get(code)
        if tag is None:
            raise OCRError(f"Apple Vision has no language for the Tesseract code {code!r}; give a BCP 47 tag "
                           '(e.g. "en-US", "hi-IN") in [parsing] ocr_languages')
        langs.append(tag)
    width, height = page.rect.width, page.rect.height
    with objc.autorelease_pool():
        png = page.get_pixmap(dpi=int(options.ocr_dpi)).tobytes("png")
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(NSData.dataWithBytes_length_(png, len(png)), None)
        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        request.setUsesLanguageCorrection_(True)
        request.setRecognitionLanguages_(langs)
        ok, error = handler.performRequests_error_([request], None)
        if not ok:
            raise OCRError(f"Apple Vision could not read page {no}: {error}")
        found = []
        for obs in request.results() or []:
            top = obs.topCandidates_(1)
            if not top:
                continue
            box = obs.boundingBox()  # normalized, origin at the bottom left
            x0, x1 = box.origin.x * width, (box.origin.x + box.size.width) * width
            # The top and bottom of the line at its left edge: on a page scanned askew the
            # bounding box is taller than the line, and boxes of consecutive lines overlap.
            y0, y1 = (1 - obs.topLeft().y) * height, (1 - obs.bottomLeft().y) * height
            text = str(top[0].string()).strip()
            if text:
                found.append((text, x0, x1, y0, y1))
    return _group_lines(found, no)


def _group_lines(found: list[tuple[str, float, float, float, float]], no: int) -> list[_Line]:
    """Lines (text, x0, x1, y0, y1) in reading order -> lines with block numbers: a line
    joins the block above it when it starts within a line's height of it and overlaps it
    horizontally. Paragraphs across blocks are joined later, as for any PDF."""
    out: list[_Line] = []
    block, prev = -1, None
    for text, x0, x1, y0, y1 in found:
        if prev is None or y0 - prev[4] > (prev[4] - prev[3]) or min(x1, prev[2]) <= max(x0, prev[1]):
            block += 1
        out.append(_Line(no, block, text, y0, y1, 0.0))
        prev = (text, x0, x1, y0, y1)
    return out


def _google(doc, pages: list[int], options: ParseOptions) -> dict[int, list[_Line]]:
    import httpx

    key = os.environ.get(options.google_api_key_env, "")
    if not key:
        raise OCRError(f'ocr_engine = "google" needs a Google Cloud API key with the Vision API enabled in '
                       f"${options.google_api_key_env}")
    dpi = int(options.ocr_dpi)
    scale = 72.0 / dpi  # image pixels to PDF points
    out: dict[int, list[_Line]] = {}
    for start in range(0, len(pages), GOOGLE_BATCH):
        batch = pages[start:start + GOOGLE_BATCH]
        images = [base64.b64encode(doc[no - 1].get_pixmap(dpi=dpi).tobytes("png")).decode("ascii") for no in batch]
        body = {"requests": [{"image": {"content": img}, "features": [{"type": "DOCUMENT_TEXT_DETECTION"}]}
                             for img in images]}
        try:
            r = httpx.post(GOOGLE_VISION_URL, json=body, headers={"X-Goog-Api-Key": key}, timeout=180)
        except httpx.HTTPError as exc:
            raise OCRError(f"Google Vision could not be reached: {type(exc).__name__}: {exc}") from exc
        if r.status_code != 200:
            raise OCRError(f"Google Vision returned HTTP {r.status_code}: {_google_message(r)}")
        responses = r.json().get("responses", [])
        for no, resp in zip(batch, responses, strict=False):
            if "error" in resp:
                raise OCRError(f"Google Vision could not read page {no}: {resp['error'].get('message', resp['error'])}")
            out[no] = _google_lines(resp.get("fullTextAnnotation") or {}, no, scale)
        for no in batch[len(responses):]:
            raise OCRError(f"Google Vision returned no result for page {no}")
    return out


def _google_message(r) -> str:
    try:
        return str(r.json()["error"]["message"])[:300]
    except Exception:
        return r.text[:300]


def _google_lines(annotation: dict, no: int, scale: float) -> list[_Line]:
    """Lines from Vision's fullTextAnnotation: one block per paragraph, lines split at
    the line breaks Vision detected, a hyphen kept where it marks a break in a word."""
    out: list[_Line] = []
    para_no = 0
    for page in annotation.get("pages", [])[:1]:
        for block in page.get("blocks", []):
            for para in block.get("paragraphs", []):
                ys = [v.get("y", 0) for v in (para.get("boundingBox") or {}).get("vertices", [])] or [0]
                y0, y1 = min(ys) * scale, max(ys) * scale
                current = ""
                for word in para.get("words", []):
                    for sym in word.get("symbols", []):
                        current += sym.get("text", "")
                        brk = ((sym.get("property") or {}).get("detectedBreak") or {}).get("type")
                        if brk in ("SPACE", "SURE_SPACE"):
                            current += " "
                        elif brk in ("EOL_SURE_SPACE", "LINE_BREAK", "HYPHEN"):
                            if brk == "HYPHEN" and not current.endswith("-"):
                                current += "-"
                            if current.strip():
                                out.append(_Line(no, para_no, current.strip(), y0, y1, 0.0))
                            current = ""
                if current.strip():
                    out.append(_Line(no, para_no, current.strip(), y0, y1, 0.0))
                para_no += 1
    return out


def _cache_get(options: ParseOptions, key: str) -> list | None:
    if options.cache_dir is None:
        return None
    path = Path(options.cache_dir) / f"{key}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _cache_put(options: ParseOptions, key: str, value: list) -> None:
    if options.cache_dir is None:
        return
    folder = Path(options.cache_dir)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f".{key}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        tmp.replace(folder / f"{key}.json")
    except OSError:
        pass  # a cache that cannot be written only costs time


# --------------------------------------------------------------------------- layout


def _drop_running(lines: list[_Line], heights: list[float]) -> list[_Line]:
    """Without running headers and footers (margin text repeated, digits aside, on at
    least 3 pages: "PART E" over one part of a judgment counts) and page numbers."""

    def in_margin(x: _Line) -> bool:
        height = heights[x.page - 1] or 1.0
        middle = (x.y0 + x.y1) / 2
        return middle < height * _MARGIN or middle > height * (1 - _MARGIN)

    def norm(text: str) -> str:
        return re.sub(r"\d+", "#", " ".join(text.casefold().split()))

    seen: dict[str, set[int]] = defaultdict(set)
    for x in lines:
        if in_margin(x):
            seen[norm(x.text)].add(x.page)
    running = {k for k, pages in seen.items() if len(pages) >= 3}
    return [x for x in lines if not (in_margin(x) and (norm(x.text) in running or _PAGE_NUMBER.match(x.text)))]


def _join(parts: list[str]) -> str:
    out = ""
    for part in parts:
        part = part.strip()
        if not out:
            out = part
        elif out.endswith("­"):  # a soft hyphen: the word continues
            out = out[:-1] + part
        elif out.endswith("-") and not out.endswith(" -") and len(out) > 1 and out[-2].isalpha() and part[:1].islower():
            out = out[:-1] + part  # "crimi-" + "nalises"
        else:
            out = f"{out} {part}"
    return out.replace("­", "")


def _blocks(lines: list[_Line]) -> list[tuple[str, str, str]]:
    grouped: dict[tuple[int, int], list[_Line]] = {}
    for x in lines:
        grouped.setdefault((x.page, x.block), []).append(x)
    sizes: Counter[float] = Counter()
    for x in lines:
        if x.size:
            sizes[x.size] += len(x.text)
    body = sizes.most_common(1)[0][0] if sizes else 0.0

    items: list[tuple[int, str, float, float, float]] = []  # (page, text, heading size or 0, top, bottom)
    for (page, _), group in grouped.items():
        text = _join([x.text for x in group])
        size = min(x.size for x in group)
        heading = (body > 0 and size >= body * _HEADING_RATIO and len(group) <= 3 and len(text) <= _HEADING_MAX_CHARS
                   and not text.endswith(".") and any(c.isalpha() for c in text))
        items.append((page, text, size if heading else 0.0, min(x.y0 for x in group), max(x.y1 for x in group)))
    sizes_of = [round(min(x.size for x in g)) for g in grouped.values()]  # 0 when unknown (OCR): one class
    gaps = sorted(b[3] - a[4] for a, b in zip(items, items[1:]) if a[0] == b[0] and b[3] >= a[4])
    usual = gaps[len(gaps) // 2] if gaps else 0.0  # the median gap between consecutive blocks of a page

    merged: list[list] = []  # [page, text, heading size, bottom, type size]
    for (page, text, hsize, top, bottom), size in zip(items, sizes_of):
        prev = None
        for cand in reversed(merged[-4:]):  # the last block in the same type: footnotes between are skipped
            if cand[2]:
                break
            if cand[4] == size:
                prev = cand
                break
        if prev is not None and not hsize and not _ENDS_SENTENCE.search(prev[1]):
            near = page != prev[0] or top - prev[3] <= max(2 * usual, usual + 6)
            if text[:1].islower() or (near and not _NEW_ITEM.match(text)):
                prev[1], prev[0], prev[3] = _join([prev[1], text]), page, bottom
                continue
        merged.append([page, text, hsize, bottom, size])

    levels = {s: i + 1 for i, s in enumerate(sorted({m[2] for m in merged if m[2]}, reverse=True)[:3])}
    path: dict[int, str] = {}
    out: list[tuple[str, str, str]] = []
    for page, text, hsize, _, _ in merged:
        if hsize:
            level = levels.get(hsize, 3)
            path = {k: v for k, v in path.items() if k < level}
            out.append((text, "heading", " > ".join(v for _, v in sorted(path.items()))))
            path[level] = text
        else:
            out.append((text, "pdf_block", " > ".join(v for _, v in sorted(path.items())) or f"page {page}"))
    return out
