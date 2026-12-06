"""A parser change that splits a passage into other sentences (parse/5: no split after "v.")
derives every kept passage's claims again from the extraction cache, so their sentence
indices follow the new split; only a passage whose cited sentences changed is extracted again."""

import re

import dakc.compiler as compiler_mod
from dakc import versions
from dakc.compiler import Compiler
from dakc.providers import make_provider
from dakc.provenance.verify import verify_against_full
from dakc.storage import Store

from tests.conftest import write_files

OLD = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")
DOCS = {
    "case.md": "# Case\n\nNaz Foundation v. Government of NCT of Delhi was decided in 2009. Koushal reversed it.\n",
    "notes.md": "# Notes\n\nKafka runs on three nodes. Redis caches sessions.\n",
}


def test_a_resplit_passage_is_extracted_again_and_the_others_come_from_the_cache(tmp_path, monkeypatch):
    src, store = tmp_path / "knowledge", Store(tmp_path / ".dakc" / "dakc.db")
    write_files(src, DOCS)
    with monkeypatch.context() as m:  # what an older parser did
        m.setattr(compiler_mod, "split_sentences", lambda t: [s.strip() for s in OLD.split(t) if s.strip()])
        m.setattr(versions, "PARSER", "parse/4")
        Compiler(store, make_provider("mock"), src, jobs=1).run()
    rep, _ = Compiler(store, make_provider("mock"), src, jobs=1).run()
    assert rep.n("parser_changed") == 2
    assert rep.n("cached_sentences_changed") == 1 and rep.usage.calls == 1  # case.md only
    assert rep.usage.cache_hits == 1  # notes.md
    equal, detail = verify_against_full(store, src, make_provider("mock"), {})
    assert equal, detail
    store.close()
