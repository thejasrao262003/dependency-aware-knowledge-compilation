"""An extractor that reads the heading path (reads_heading = True, as the LLM extractor does)
gets each passage's heading, and a heading change re-extracts the passages under it, so an
incremental build still equals a full one. Extractors without the attribute are untouched."""

from __future__ import annotations

from dataclasses import replace

from dakc.compiler import Compiler
from dakc.providers import make_provider
from dakc.providers.base import ExtractResult
from dakc.provenance.verify import verify_against_full, verify_store
from dakc.storage import Store

from tests.conftest import write_files

DOCS = {
    "guide.md": "# Guide\n\n## Setup\n\nHub supports Feature001.\n\nHub supports Feature002.\n\nHub supports Feature003.\n",
    "notes.md": "# Notes\n\nHub works with Tool001.\n",
}


class HeadingExtractor:
    """The heuristic's claims, prefixed with the last part of the heading they were read under."""

    is_llm, free, reads_heading = False, True, True

    def __init__(self):
        self.inner = make_provider("mock").extractor
        self.fingerprint = "heading-test/1:" + self.inner.fingerprint
        self.calls: list[tuple[str, str]] = []

    def extract(self, passage_text, targets=None, heading=""):
        self.calls.append((passage_text, heading))
        res = self.inner.extract(passage_text, targets)
        where = heading.rsplit(" > ", 1)[-1]
        return ExtractResult([replace(c, text=f"Under {where}, {c.text}") for c in res.claims], 0, 0)


def bundle_with(extractor):
    bundle = make_provider("mock")
    bundle.extractor = extractor
    return bundle


def build(store, src, extractor):
    report, _ = Compiler(store, bundle_with(extractor), src, jobs=1).run()
    return report


def claims(store) -> set[str]:
    return {c.text for c in store.load_state().of("claim").values()}


def test_the_heading_is_passed_and_a_new_heading_re_extracts_only_the_passages_under_it(tmp_path):
    src, store, ex = tmp_path / "knowledge", Store(tmp_path / ".dakc" / "dakc.db"), HeadingExtractor()
    write_files(src, DOCS)
    build(store, src, ex)
    assert ("Hub supports Feature002.", "Guide > Setup") in ex.calls
    assert "Under Setup, Hub supports Feature002." in claims(store)

    ex.calls.clear()
    write_files(src, {"guide.md": DOCS["guide.md"].replace("Hub supports Feature002.", "### Later\n\nHub supports Feature002.")})
    report = build(store, src, ex)
    assert sorted(t for t, _ in ex.calls) == ["Hub supports Feature002.", "Hub supports Feature003."]
    assert {h for _, h in ex.calls} == {"Guide > Setup > Later"}
    assert report.n("heading_changed_reextract") == 2 and report.counts["passages_added"] == 2
    got = claims(store)
    assert "Under Later, Hub supports Feature003." in got and "Under Setup, Hub supports Feature003." not in got
    assert "Under Setup, Hub supports Feature001." in got  # above the new heading: not read again

    assert verify_store(store).ok
    equal, detail = verify_against_full(store, src, bundle_with(HeadingExtractor()), {})
    assert equal, detail
    store.close()


def test_the_same_text_under_another_heading_is_not_served_from_the_cache(tmp_path):
    src, store, ex = tmp_path / "knowledge", Store(tmp_path / ".dakc" / "dakc.db"), HeadingExtractor()
    write_files(src, {"a.md": "# Alpha\n\nHub supports Feature001.\n"})
    build(store, src, ex)
    write_files(src, {"b.md": "# Beta\n\nHub supports Feature001.\n"})
    build(store, src, ex)
    assert [h for _, h in ex.calls] == ["Alpha", "Beta"]
    assert {"Under Alpha, Hub supports Feature001.", "Under Beta, Hub supports Feature001."} <= claims(store)
    store.close()


def test_an_extractor_without_reads_heading_is_not_given_it_nor_called_again(tmp_path):
    src, store = tmp_path / "knowledge", Store(tmp_path / ".dakc" / "dakc.db")
    write_files(src, DOCS)
    report = build(store, src, make_provider("mock").extractor)
    write_files(src, {"guide.md": DOCS["guide.md"].replace("Hub supports Feature002.", "### Later\n\nHub supports Feature002.")})
    report = build(store, src, make_provider("mock").extractor)
    assert report.n("passage_heading_changed") == 2 and report.counts["passages_added"] == 0
    store.close()
