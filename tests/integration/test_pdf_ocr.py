"""OCR in a workspace: a scanned page is read, skipped with a note, or fails the compile
without committing; installing Tesseract or changing [parsing] re-reads PDFs only."""

from __future__ import annotations

import pytest

pytest.importorskip("pymupdf")

import dakc  # noqa: E402
from dakc.errors import CompileFailed, InvalidArgument  # noqa: E402
from dakc.parsing import pdf as pdfmod  # noqa: E402

from tests.conftest import write_files  # noqa: E402
from tests.unit.test_pdf_ocr import scanned_pdf  # noqa: E402


def workspace(root, parsing: str = ""):
    write_files(root / "knowledge", {"notes.md": "# Notes\n\nKafka runs on three nodes.\n"})
    (root / "knowledge" / "judgment.pdf").write_bytes(scanned_pdf())
    (root / "dakc.toml").write_text(f'[dakc]\nsource_dir = "knowledge"\nprovider = "heuristic"\n{parsing}', encoding="utf-8")
    return root


def fake_tesseract(page, no, options):
    return [pdfmod._Line(no, 0, "Section 377 is read down by the Supreme Court.", 100, 120, 0.0)]


def test_without_tesseract_scanned_pages_wait_until_it_is_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(pdfmod, "tesseract_version", lambda: None)
    with dakc.open(workspace(tmp_path / "ws")) as kb:
        rep = kb.compile()
        assert rep.status == "committed"
        assert any("judgment.pdf: page 2 without a text layer" in n for n in rep.notes)
        assert not kb.artifacts("claim", query="Section 377")

        monkeypatch.setattr(pdfmod, "tesseract_version", lambda: "5.5.2")  # Tesseract installed
        monkeypatch.setattr(pdfmod, "_tesseract", fake_tesseract)
        assert any(o.startswith("OCR setup changed") for o in kb.status().outdated)
        rep = kb.compile()
        assert rep.status == "committed" and rep.counts["sources_processed"] == 1  # the PDF, not notes.md
        assert any("OCR setup changed" in n for n in rep.notes)
        assert kb.artifacts("claim", query="Section 377")
        assert kb.compile().status == "noop"
        assert kb.verify(against_full=True).ok


def test_a_failed_ocr_call_commits_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with dakc.open(workspace(tmp_path / "ws", '\n[parsing]\nocr_engine = "google"\n')) as kb:
        with pytest.raises(CompileFailed, match="judgment.pdf: .*needs a Google Cloud API key") as err:
            kb.compile()
        assert err.value.preserved and not kb.store.head  # nothing committed: the next compile reads the PDF again


def test_ocr_off_reads_only_the_text_layer(tmp_path, monkeypatch):
    monkeypatch.setattr(pdfmod, "_tesseract", lambda *a: pytest.fail("OCR must not run"))
    with dakc.open(workspace(tmp_path / "ws", '\n[parsing]\nocr = "off"\n')) as kb:
        rep = kb.compile()
        assert rep.status == "committed" and not any("text layer" in n for n in rep.notes)


def test_invalid_parsing_options_are_refused(tmp_path):
    with dakc.open(workspace(tmp_path / "ws", '\n[parsing]\nocr = "sometimes"\n')) as kb:
        with pytest.raises(InvalidArgument, match=r"\[parsing\] ocr must be one of"):
            kb.compile()
