"""The claim check ([check], dakc.providers.check): claims their passage does not support are
rejected, claims that cite too few sentences get the ones they need, verdicts are cached,
and turning the check on or off re-checks passages without extracting them again.

A word-overlap scorer stands in for MiniCheck, so these tests need neither torch nor a model."""

from __future__ import annotations

import re

import pytest

import dakc
from dakc.claims import ExtractedClaim
from dakc.compiler import Compiler
from dakc.errors import InvalidArgument
from dakc.providers import check as checkmod
from dakc.providers import make_provider
from dakc.providers.base import ExtractResult
from dakc.providers.check import CheckSettings, ClaimChecker
from dakc.provenance.verify import verify_against_full, verify_store
from dakc.storage import Store

from tests.conftest import write_files

WORD = re.compile(r"[a-z0-9]{3,}")


class OverlapScorer:
    """Supported (1.0) when every word of three or more letters of the claim is in the document."""

    fingerprint = "overlap/1"

    def __init__(self):
        self.pairs: list[tuple[str, str]] = []

    def score(self, pairs):
        self.pairs += pairs
        return [1.0 if set(WORD.findall(c.lower())) <= set(WORD.findall(d.lower())) else 0.0 for d, c in pairs]


class ScriptedExtractor:
    """Claims written per passage text, with the evidence an LLM might (wrongly) give."""

    is_llm, free, reads_heading = False, True, False
    fingerprint = "scripted/1"
    SCRIPT = {
        "The Delhi High Court read down Section 377 in 2009. It held the provision unconstitutional.": [
            ExtractedClaim("The Delhi High Court read down Section 377 in 2009.", ("Delhi High Court",), (0,)),
            # "It" is resolved from sentence 1, but only sentence 2 is cited:
            ExtractedClaim("The Delhi High Court held the provision unconstitutional.", ("Delhi High Court",), (1,)),
            # Not in the passage at all:
            ExtractedClaim("The Supreme Court upheld the Delhi High Court.", ("Supreme Court",), (0,)),
        ],
    }

    def __init__(self):
        self.calls = 0

    def extract(self, passage_text, targets=None):
        self.calls += 1
        return ExtractResult(list(self.SCRIPT.get(passage_text, [])), 0, 0)


DOCS = {"naz.md": "# Naz\n\nThe Delhi High Court read down Section 377 in 2009. It held the provision unconstitutional.\n"}


def bundle(extractor, scorer=None):
    b = make_provider("mock")
    b.extractor = extractor
    if scorer is not None:
        b.checker = ClaimChecker(scorer)
    return b


def claims(store) -> dict[str, tuple]:
    st = store.load_state()
    return {c.text: c.supports[0][3] for c in st.of("claim").values()}


@pytest.fixture
def ws(tmp_path):
    src = tmp_path / "knowledge"
    write_files(src, DOCS)
    store = Store(tmp_path / ".dakc" / "dakc.db")
    yield src, store
    store.close()


def test_unsupported_claims_are_rejected_and_missing_evidence_is_added(ws):
    src, store = ws
    rep, _ = Compiler(store, bundle(ScriptedExtractor(), OverlapScorer()), src, jobs=1).run()
    got = claims(store)
    assert "The Supreme Court upheld the Delhi High Court." not in got
    assert got["The Delhi High Court read down Section 377 in 2009."] == (0,)
    assert got["The Delhi High Court held the provision unconstitutional."] == (0, 1)  # sentence 1 names the court
    assert rep.n("claim_rejected") == 1 and rep.n("claim_evidence_widened") == 1 and rep.counts["claims_checked"] == 3
    assert any("1 of 3 claims rejected" in n for n in rep.notes)
    assert verify_store(store).ok
    equal, detail = verify_against_full(store, src, bundle(ScriptedExtractor(), OverlapScorer()), {})
    assert equal, detail


def test_turning_the_check_on_and_off_does_not_extract_again(ws):
    src, store = ws
    ex = ScriptedExtractor()
    Compiler(store, bundle(ex), src, jobs=1).run()
    assert "The Supreme Court upheld the Delhi High Court." in claims(store) and ex.calls == 1

    scorer = OverlapScorer()
    rep, _ = Compiler(store, bundle(ex, scorer), src, jobs=1).run()  # on: checked, from the extraction cache
    assert ex.calls == 1 and rep.usage.cache_hits == 1 and scorer.pairs
    assert "The Supreme Court upheld the Delhi High Court." not in claims(store)
    assert rep.n("claim_retracted") == 0 and rep.n("retract_claim") == 1

    n = len(scorer.pairs)
    assert Compiler(store, bundle(ex, scorer), src, jobs=1).run()[0].status == "noop" and len(scorer.pairs) == n

    rep, _ = Compiler(store, bundle(ex), src, jobs=1).run()  # off again: the claim is back, no extraction
    assert ex.calls == 1 and "The Supreme Court upheld the Delhi High Court." in claims(store)


def test_verdicts_are_cached(ws):
    src, store = ws
    ex, scorer = ScriptedExtractor(), OverlapScorer()
    Compiler(store, bundle(ex, scorer), src, jobs=1).run()
    n = len(scorer.pairs)
    write_files(src, {"copy.md": DOCS["naz.md"].replace("# Naz", "# Naz")})  # the same passage in a second file
    Compiler(store, bundle(ex, scorer), src, jobs=1).run()
    assert len(scorer.pairs) == n  # same text, heading and claims: the verdicts come from the cache


def test_the_checker_reads_the_heading_path():
    seen = OverlapScorer()
    claim = ExtractedClaim("Indu Malhotra wrote: history owes an apology.", ("Indu Malhotra",), (0,))
    verdicts = ClaimChecker(seen).check("History owes an apology.", "Navtej > Opinion of Indu Malhotra, wrote", [claim])
    assert verdicts[0].evidence == (0,) and seen.pairs[0][0].startswith("Navtej > Opinion of Indu Malhotra")


def test_check_settings_are_validated_and_reported_by_status(tmp_path, monkeypatch):
    write_files(tmp_path / "knowledge", DOCS)
    (tmp_path / "dakc.toml").write_text('[dakc]\nsource_dir = "knowledge"\nprovider = "heuristic"\n', encoding="utf-8")
    with dakc.open(tmp_path) as kb:
        kb.compile()
    monkeypatch.setattr(checkmod, "MiniCheckScorer", lambda *a, **k: OverlapScorer())
    (tmp_path / "dakc.toml").write_text('[dakc]\nsource_dir = "knowledge"\nprovider = "heuristic"\n\n[check]\nthreshold = 0.7\n',
                                        encoding="utf-8")
    with dakc.open(tmp_path) as kb:
        assert "the claim check was turned on" in kb.status().outdated
        assert kb.compile().status == "committed"
        assert kb.compile().status == "noop"
    for bad in ({"model": "gpt"}, {"threshold": 1.5}, {"device": "tpu"}, {"thresold": 0.5}):
        with pytest.raises(ValueError):
            CheckSettings.from_config(bad)
    (tmp_path / "dakc.toml").write_text('[dakc]\nsource_dir = "knowledge"\n\n[check]\ndevice = "tpu"\n', encoding="utf-8")
    with dakc.open(tmp_path) as kb, pytest.raises(InvalidArgument, match=r"\[check\] device"):
        kb.compile()
