"""dakc aliases: suggestions come from the built entities, and adding one to [aliases] merges
the pages on the next compile, after which it is no longer suggested."""

import dakc
from dakc.claims import ExtractedClaim
from dakc.providers import make_provider
from dakc.providers.base import ExtractResult
from dakc.workspace import Workspace

from tests.conftest import write_files

DOCS = {
    "a.md": "# A\n\nSection 377 IPC was enacted in 1860.\n",
    "b.md": "# B\n\nSection 377 of the Indian Penal Code was read down in 2018.\n",
}


class NamingExtractor:
    """One claim per passage, naming the provision the way the passage does (as an LLM would)."""

    is_llm, free, fingerprint = False, True, "naming/1"

    def extract(self, passage_text, targets=None):
        name = "Section 377 IPC" if "IPC" in passage_text else "Section 377 of the Indian Penal Code"
        return ExtractResult([ExtractedClaim(passage_text, (name,), (0,))], 0, 0)


def test_a_suggestion_added_to_aliases_merges_the_pages(tmp_path, monkeypatch):
    def provider(self, override=None):
        bundle = make_provider("heuristic")
        bundle.extractor = NamingExtractor()
        return bundle

    monkeypatch.setattr(Workspace, "provider", provider)
    write_files(tmp_path / "knowledge", DOCS)
    toml = '[dakc]\nsource_dir = "knowledge"\nprovider = "heuristic"\n'
    (tmp_path / "dakc.toml").write_text(toml, encoding="utf-8")
    with dakc.open(tmp_path) as kb:
        kb.compile()
        assert len(kb.artifacts("page")) == 2
        (group,) = kb.alias_suggestions()
    assert {group.canonical, *group.names} == {"Section 377 IPC", "Section 377 of the Indian Penal Code"}

    aliases = "".join(f'"{n}" = "{group.canonical}"\n' for n in group.names)
    (tmp_path / "dakc.toml").write_text(f"{toml}\n[aliases]\n{aliases}", encoding="utf-8")
    with dakc.open(tmp_path) as kb:
        kb.compile()
        assert kb.alias_suggestions() == []
        (page,) = kb.artifacts("page")
        content = kb.read(page.id).text
        assert "1860" in content and "2018" in content
