"""PDFs read as paragraphs (dakc.parsing.pdf): reflow, running headers and footers, headings,
and OCR of scanned pages with Tesseract or Google Vision."""

from __future__ import annotations

import base64
import json

import pytest

pymupdf = pytest.importorskip("pymupdf")

from dakc.parsing import OCRError, ParseOptions, parse_bytes  # noqa: E402
from dakc.parsing import pdf as pdfmod  # noqa: E402

BODY = [
    "The petitioners challenged Section 377 of the Indian Penal Code before the Delhi High Court in 2001. The court "
    "heard the matter over several years and the arguments were extensive and detailed, and the hearing con-",
    "tinued into 2009, when the bench delivered its judgment. It held that the provision, in so far as it criminalises "
    "consensual sexual acts of adults in private, violates Articles 14, 15 and 21 of the Constitution and must be read "
    "down accordingly by the",
    "courts below. The Union of India did not appeal.",
]
SCAN_TEXT = "Section 377 is read down. The judgment in Koushal is overruled."


def text_pdf() -> bytes:
    doc = pymupdf.open()
    for i, para in enumerate(BODY, 1):
        page = doc.new_page()
        page.insert_text((72, 40), "IN THE HIGH COURT OF DELHI AT NEW DELHI", fontsize=9)
        if i == 1:
            page.insert_textbox(pymupdf.Rect(72, 90, 520, 130), "Naz Foundation v. Government of NCT of Delhi", fontsize=18)
        page.insert_textbox(pymupdf.Rect(72, 150, 520, 500), para, fontsize=11)
        page.insert_text((290, 810), f"Page {i} of {len(BODY)}", fontsize=9)
    return doc.tobytes()


def scanned_pdf(text: str = SCAN_TEXT) -> bytes:
    """One text page, then one page that is only an image of text (no text layer)."""
    src = pymupdf.open()
    page = src.new_page()
    page.insert_textbox(pymupdf.Rect(50, 80, 550, 300), text, fontsize=14)
    pix = page.get_pixmap(dpi=200)
    out = pymupdf.open()
    first = out.new_page()
    first.insert_textbox(pymupdf.Rect(72, 72, 520, 200), "This page has a text layer about the Constitution of India.",
                         fontsize=11)
    scan = out.new_page(width=page.rect.width, height=page.rect.height)
    scan.insert_image(scan.rect, pixmap=pix)
    return out.tobytes()


def blocks(raw: bytes, **opts) -> list[tuple[str, str, str]]:
    return [(b.kind, b.heading, b.text) for b in parse_bytes(raw, "pdf", ParseOptions(**opts)).blocks]


def test_paragraphs_are_rejoined_across_lines_blocks_and_pages():
    out = blocks(text_pdf(), ocr="off")
    assert out[0] == ("heading", "", "Naz Foundation v. Government of NCT of Delhi")
    assert len(out) == 2
    kind, heading, text = out[1]
    assert kind == "pdf_block" and heading == "Naz Foundation v. Government of NCT of Delhi"
    assert "the hearing continued into 2009" in text  # "con-" + "tinued", across a page break
    assert "read down accordingly by the courts below." in text  # a paragraph continued on the next page


def test_running_headers_footers_and_page_numbers_are_dropped():
    text = " ".join(t for _, _, t in blocks(text_pdf(), ocr="off"))
    assert "IN THE HIGH COURT" not in text and "Page 1 of" not in text and "Page 3 of" not in text


def test_a_document_without_headings_labels_paragraphs_with_their_page():
    doc = pymupdf.open()
    for words in ("Kafka runs on three nodes.", "Redis caches Sessions."):
        doc.new_page().insert_textbox(pymupdf.Rect(72, 72, 520, 200), words, fontsize=11)
    assert blocks(doc.tobytes(), ocr="off") == [("pdf_block", "page 1", "Kafka runs on three nodes."),
                                                 ("pdf_block", "page 2", "Redis caches Sessions.")]


def test_a_line_end_hyphen_joins_only_a_word_continued_in_lower_case():
    assert pdfmod._join(["crimi-", "nalises"]) == "criminalises"
    assert pdfmod._join(["Sections 375 -", "377"]) == "Sections 375 - 377"  # a dash, not a broken word
    assert pdfmod._join(["COVID-", "19"]) == "COVID- 19"  # the next line does not continue a word in lower case
    # The rule cannot tell a compound split at its own hyphen from a broken word:
    assert pdfmod._join(["state-", "of-the-art"]) == "stateof-the-art"


def test_scanned_page_without_tesseract_is_skipped_with_a_note(monkeypatch):
    monkeypatch.setattr(pdfmod, "tesseract_version", lambda: None)
    doc = parse_bytes(scanned_pdf(), "pdf", ParseOptions())
    assert [b.text for b in doc.blocks] == ["This page has a text layer about the Constitution of India."]
    assert len(doc.warnings) == 1 and "page 2 without a text layer" in doc.warnings[0]
    assert "install Tesseract" in doc.warnings[0]


def test_ocr_always_without_tesseract_fails(monkeypatch):
    monkeypatch.setattr(pdfmod, "tesseract_version", lambda: None)
    with pytest.raises(OCRError, match="needs Tesseract"):
        parse_bytes(scanned_pdf(), "pdf", ParseOptions(ocr="always"))


def test_ocr_off_ignores_scanned_pages():
    doc = parse_bytes(scanned_pdf(), "pdf", ParseOptions(ocr="off"))
    assert len(doc.blocks) == 1 and doc.warnings == ()


@pytest.mark.skipif(pdfmod.tesseract_version() is None, reason="Tesseract is not installed")
def test_tesseract_reads_a_scanned_page(tmp_path):
    doc = parse_bytes(scanned_pdf(), "pdf", ParseOptions(cache_dir=tmp_path))
    text = " ".join(b.text for b in doc.blocks)
    assert "text layer about the Constitution" in text
    assert "Section 377 is read down" in text and "Koushal is overruled" in text
    assert doc.warnings == () and len(list(tmp_path.glob("*.json"))) == 1  # page 2 cached


def test_ocr_text_is_cached_by_file_page_and_settings(tmp_path, monkeypatch):
    calls = []

    def fake_tesseract(page, no, options):
        calls.append(no)
        return [pdfmod._Line(no, 0, "Kafka runs on three nodes.", 100, 120, 0.0)]

    monkeypatch.setattr(pdfmod, "tesseract_version", lambda: "5.0.0")
    monkeypatch.setattr(pdfmod, "_tesseract", fake_tesseract)
    raw = scanned_pdf()
    first = parse_bytes(raw, "pdf", ParseOptions(cache_dir=tmp_path))
    second = parse_bytes(raw, "pdf", ParseOptions(cache_dir=tmp_path))
    assert first.blocks == second.blocks and calls == [2]
    parse_bytes(raw, "pdf", ParseOptions(cache_dir=tmp_path, ocr_languages="eng+hin"))  # other settings: read again
    monkeypatch.setattr(pdfmod, "tesseract_version", lambda: "5.1.0")  # another Tesseract: read again
    parse_bytes(raw, "pdf", ParseOptions(cache_dir=tmp_path))
    assert calls == [2, 2, 2]


def test_the_parser_version_carries_the_ocr_setup(monkeypatch):
    monkeypatch.setattr(pdfmod, "tesseract_version", lambda: "5.5.2")
    assert ParseOptions().key() == "ocr=auto:tesseract-5.5.2:eng:300"
    assert ParseOptions(ocr="off").key() == "ocr=off"
    assert ParseOptions(ocr_engine="google").key() == "ocr=auto:google:300"
    monkeypatch.setattr(pdfmod, "tesseract_version", lambda: None)
    assert ParseOptions().key() == "ocr=auto:tesseract-missing:eng:300"


@pytest.mark.parametrize("bad", [{"ocr": "sometimes"}, {"ocr_engine": "abbyy"}, {"ocr_dpi": 20}, {"orc": "auto"}])
def test_invalid_parsing_options_are_refused(bad):
    with pytest.raises(ValueError):
        ParseOptions.from_config(bad)


# --------------------------------------------------------------------------- Google Vision


class FakeResponse:
    def __init__(self, status: int, payload: dict):
        self.status_code, self._payload = status, payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


def vision_annotation(lines: list[str], hyphen_after: int | None = None) -> dict:
    """A fullTextAnnotation with one paragraph: each line's words, a break after each."""
    words = []
    for li, line in enumerate(lines):
        tokens = line.split()
        for wi, token in enumerate(tokens):
            symbols = [{"text": c} for c in token]
            last = wi == len(tokens) - 1
            brk = ("HYPHEN" if li == hyphen_after else "EOL_SURE_SPACE") if last else "SPACE"
            symbols[-1]["property"] = {"detectedBreak": {"type": brk}}
            words.append({"symbols": symbols})
    para = {"boundingBox": {"vertices": [{"x": 100, "y": 400}, {"x": 900, "y": 400}, {"x": 900, "y": 700}, {"x": 100, "y": 700}]},
            "words": words}
    return {"pages": [{"blocks": [{"paragraphs": [para]}]}], "text": "\n".join(lines)}


def test_google_vision_reads_scanned_pages(monkeypatch):
    sent = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.update(url=url, body=json, headers=headers)
        return FakeResponse(200, {"responses": [{"fullTextAnnotation": vision_annotation(
            ["Section 377 is read", "down. The judgment in Kou", "shal is overruled."], hyphen_after=1)}]})

    import httpx

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    doc = parse_bytes(scanned_pdf(), "pdf", ParseOptions(ocr_engine="google"))
    assert [b.text for b in doc.blocks][-1] == "Section 377 is read down. The judgment in Koushal is overruled."
    assert sent["url"] == pdfmod.GOOGLE_VISION_URL and sent["headers"] == {"X-Goog-Api-Key": "test-key"}
    (request,) = sent["body"]["requests"]  # only the scanned page is sent
    assert request["features"] == [{"type": "DOCUMENT_TEXT_DETECTION"}]
    assert base64.b64decode(request["image"]["content"])[:8] == b"\x89PNG\r\n\x1a\n"


def test_google_vision_without_a_key_fails(monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(OCRError, match=r"needs a Google Cloud API key .*\$GOOGLE_API_KEY"):
        parse_bytes(scanned_pdf(), "pdf", ParseOptions(ocr_engine="google"))


@pytest.mark.parametrize("response", [
    FakeResponse(403, {"error": {"message": "Cloud Vision API has not been used in project"}}),
    FakeResponse(200, {"responses": [{"error": {"message": "Bad image data"}}]}),
])
def test_google_vision_errors_fail_with_the_reason(monkeypatch, response):
    import httpx

    monkeypatch.setattr(httpx, "post", lambda *a, **k: response)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    with pytest.raises(OCRError, match="Google Vision") as err:
        parse_bytes(scanned_pdf(), "pdf", ParseOptions(ocr_engine="google"))
    assert ("not been used" in str(err.value)) or ("Bad image data" in str(err.value))


# --------------------------------------------------------------------------- Apple Vision


def test_apple_vision_is_keyed_by_the_macos_version(monkeypatch):
    monkeypatch.setattr(pdfmod, "apple_vision_version", lambda: "26.1")
    assert ParseOptions(ocr_engine="apple", ocr_languages="eng+hin").key() == "ocr=auto:apple-26.1:eng+hin:300"
    monkeypatch.setattr(pdfmod, "apple_vision_version", lambda: None)
    assert ParseOptions(ocr_engine="apple").key() == "ocr=auto:apple-missing:eng:300"


def test_apple_vision_without_pyobjc_fails_with_the_install_line(monkeypatch):
    monkeypatch.setattr(pdfmod, "apple_vision_version", lambda: None)
    with pytest.raises(OCRError, match=r"pip install 'dakc\[apple-ocr\]'"):
        parse_bytes(scanned_pdf(), "pdf", ParseOptions(ocr_engine="apple"))


def test_apple_vision_lines_are_grouped_into_blocks_by_gap_and_column():
    lines = pdfmod._group_lines([
        ("The petitioners challenged", 72, 500, 100, 112),
        ("Section 377 in 2001.", 72, 300, 116, 128),     # just below: same block
        ("The court ruled in 2009.", 72, 500, 160, 172),  # a gap taller than a line: new block
        ("A note in the margin.", 520, 590, 174, 186),    # no horizontal overlap: new block
    ], 3)
    assert [(x.block, x.text) for x in lines] == [(0, "The petitioners challenged"), (0, "Section 377 in 2001."),
                                                   (1, "The court ruled in 2009."), (2, "A note in the margin.")]
    assert {x.page for x in lines} == {3}


@pytest.mark.skipif(pdfmod.apple_vision_version() is None, reason="Apple Vision (macOS + PyObjC) is not available")
def test_apple_vision_reads_a_scanned_page(tmp_path):
    doc = parse_bytes(scanned_pdf(), "pdf", ParseOptions(ocr_engine="apple", cache_dir=tmp_path))
    text = " ".join(b.text for b in doc.blocks)
    assert "Section 377 is read down" in text and "Koushal is overruled" in text
