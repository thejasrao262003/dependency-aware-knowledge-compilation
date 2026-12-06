"""[labels]: kinds of claims and relations between entities, by the model or by patterns.

A stub client stands in for the model (no network): it extracts one claim per sentence with
its capitalised words as entities, writes trivial pages, and labels claims from keywords, so
the tests can tell the model's labels from the patterns'.
"""

from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from dakc.cli import app
from dakc.errors import InvalidArgument
from dakc.kb import KnowledgeBase
from dakc.labels import Label, LLMLabeller, RulesLabeller, Settings
from dakc.providers.llm import EXTRACT_SYSTEM, Completion, ProviderError

from tests.conftest import write_files

DOC = ("# Uvicorn\n\nThe Reload option is deprecated in favour of Watchfiles. Uvicorn defaults to port 8000. "
       "Uvicorn requires Python 3.9 or later. Never run Uvicorn with Reload in production.\n")
CALLS: list[str] = []
_STOP = {"The", "Never"}


class Stub:
    def __init__(self, labels: str = "ok"):
        self.labels = labels  # ok | fail
        self.fingerprint = "stub:1"

    def complete(self, system: str, user: str, json_schema: dict | None = None) -> Completion:
        if system == EXTRACT_SYSTEM:
            CALLS.append("extract")
            claims = []
            for n, sent in re.findall(r"^\[(\d+)\] (.+)$", user, re.MULTILINE):
                ents = [w for w in re.findall(r"\b[A-Z][a-zA-Z]+\b", sent) if w not in _STOP] or ["Uvicorn"]
                claims.append({"text": sent, "entities": ents, "sentences": [int(n)]})
            return Completion(json.dumps({"claims": claims}), 10, 10)
        if system.startswith("You label claims"):
            CALLS.append("label")
            if self.labels == "fail":
                raise ProviderError("stub: the model is down")
            out = []
            for n, text in re.findall(r"^\[(\d+)\] (.+)$", user, re.MULTILINE):
                kinds, rels = [], []
                if "deprecated" in text:
                    kinds.append("deprecation")
                    if "in favour of" in text:
                        rels.append({"from": "Reload", "relation": "replaced by", "to": "Watchfiles"})
                if "defaults to" in text:
                    kinds.append("default")
                if "production" in text:  # the model reads it as a warning; so do the patterns ("Never")
                    kinds.append("warning")
                if "requires" in text:  # the model does not call this a requirement; the patterns do
                    kinds.append("limitation")
                out.append({"n": int(n), "kinds": kinds, "relations": rels})
            return Completion(json.dumps({"claims": out}), 30, 15)
        CALLS.append("other")
        return Completion("Uvicorn is a server [^C1].", 5, 5)


def make_stub(labels: str = "ok") -> Stub:
    return Stub(labels)


def toml(provider: str = "custom", labels: str = 'preset = "code"', stub: str = "ok") -> str:
    out = f'[dakc]\nsource_dir = "knowledge"\nprovider = "{provider}"\n\n'
    out += f'[provider.custom]\nfactory = "tests.integration.test_labels:make_stub"\noptions = {{ labels = "{stub}" }}\n\n'
    if labels:
        out += f"[labels]\n{labels}\n"
    return out


def ws(tmp_path, **kw) -> KnowledgeBase:
    write_files(tmp_path / "knowledge", {"server.md": DOC})
    (tmp_path / "dakc.toml").write_text(toml(**kw), encoding="utf-8")
    return KnowledgeBase.open(tmp_path)


def reconfigure(kb: KnowledgeBase, tmp_path, **kw) -> KnowledgeBase:
    kb.close()
    (tmp_path / "dakc.toml").write_text(toml(**kw), encoding="utf-8")
    return KnowledgeBase.open(tmp_path)


def page(tmp_path, name: str = "reload") -> str:
    return (tmp_path / "wiki" / "pages" / f"{name}.md").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset():
    CALLS.clear()


# ---------------------------------------------------------------- settings and rules


def test_settings():
    assert Settings.from_config({}) is None
    assert Settings.from_config({"preset": "code", "mode": "off"}) is None
    s = Settings.from_config({"preset": "code", "kinds": [
        {"name": "deprecation", "description": "Removed soon.", "section": "Going away"},
        {"name": "breaking change", "description": "Breaks code.", "patterns": [r"\bbreaking\b"]}]})
    assert [k.name for k in s.kinds][-1] == "breaking change"
    assert ("deprecation", "Going away") in s.sections and ("warning", "Warnings") in s.sections
    assert s.resolve("heuristic") == "rules" and s.resolve("claude-code") == "llm"
    assert Settings.from_config({"preset": "code", "mode": "rules"}).resolve("openai") == "rules"
    with pytest.raises(ValueError, match="needs an LLM provider"):
        Settings.from_config({"preset": "code", "mode": "llm"}).resolve("heuristic")
    for bad, msg in [({"mode": "often", "preset": "code"}, "mode"), ({"preset": "cooking"}, "preset"),
                     ({"mode": "auto"}, "needs a preset"),
                     ({"kinds": [{"name": "Bad Name!", "description": "x"}]}, "lowercase"),
                     ({"kinds": [{"name": "x"}]}, "description"),
                     ({"kinds": [{"name": "x", "description": "y", "patterns": ["("]}]}, "invalid pattern"),
                     ({"preset": "code", "batch": 0}, "batch")]:
        with pytest.raises(ValueError, match=msg):
            Settings.from_config(bad)


def test_rules_labeller():
    r = RulesLabeller(Settings.from_config({"preset": "code"}))
    lab = r.label_one("The Reload option is deprecated in favour of Watchfiles.", ("Reload", "Watchfiles"))
    assert lab == Label(("deprecation",), (("Reload", "replaced by", "Watchfiles"),), "rules")
    assert r.label_one("Uvicorn defaults to port 8000.", ("Uvicorn",)).kinds == ("default",)
    assert r.label_one("Watchfiles is replaced by Reload.", ("Reload",)).relations == ()  # one entity named: no relation
    assert r.label_one("Section 377 was enacted in 1860.", ()) == Label()


def test_model_answers_are_checked():
    s = Settings.from_config({"preset": "code"})

    class Odd:
        fingerprint = "odd:1"

        def complete(self, system, user, json_schema=None):
            return Completion(json.dumps({"claims": [
                {"n": 1, "kinds": ["Deprecation", "cooking"], "relations": [
                    {"from": "reload", "relation": "replaced by", "to": "WATCHFILES"},
                    {"from": "Reload", "relation": "eats", "to": "Watchfiles"},
                    {"from": "Reload", "relation": "replaced by", "to": "Nginx"}]}]}), 1, 1)

    res = LLMLabeller(Odd(), s).label([("x", ("Reload", "Watchfiles")), ("y", ())])
    assert res.labels[0] == Label(("deprecation",), (("Reload", "replaced by", "Watchfiles"),), "model")
    assert res.labels[1] == Label((), (), "model")  # left out by the model: nothing to label


# ---------------------------------------------------------------- compiling with labels


def test_off_by_default(tmp_path):
    with ws(tmp_path, labels="") as kb:
        kb.compile()
        assert "label" not in CALLS and "## Deprecated" not in page(tmp_path)
        assert kb.labels().mode == "off" and kb.store.get_meta("labels_fp") is None


def test_patterns_without_a_model(tmp_path):
    with ws(tmp_path, provider="heuristic") as kb:
        rep = kb.compile()
        assert rep.usage.llm_calls == 0
        text = page(tmp_path, "uvicorn")
        assert "## Warnings\n\n- Never run Uvicorn with Reload in production. [^C" in text
        res = kb.labels()
        assert res.mode == "rules" and res.kinds["deprecation"] == 1 and res.kinds["requirement"] == 1
        assert res.relations["replaced by"] == 1
        assert kb.compile().status == "noop"
        assert kb.verify(against_full=True).equal_to_full_rebuild


def test_model_labels_each_claim_once(tmp_path):
    with ws(tmp_path) as kb:
        rep = kb.compile()
        assert rep.counts["claims_labelled"] == 4 and CALLS.count("label") == 1
        assert rep.usage.by_stage["label"] == 1
        text = page(tmp_path)
        assert "## Deprecated\n\n- The Reload option is deprecated in favour of Watchfiles. [^C" in text
        res = kb.labels()
        assert res.mode == "llm" and res.by_model == 4 and res.by_rules == 0
        assert res.kinds["limitation"] == 1 and res.kinds["requirement"] == 0  # the model's, not the patterns'
        [c] = kb.labels(relation="replaced by").claims
        assert c.relations == [["Reload", "replaced by", "Watchfiles"]] and c.sources == ["server.md"] and c.by == "model"
        assert [c.text for c in kb.labels(kind="default", entity="uvicorn").claims] == ["Uvicorn defaults to port 8000."]
        CALLS.clear()
        assert kb.compile().status == "noop" and "label" not in CALLS
        assert kb.verify(against_full=True, allow_cost=True).equal_to_full_rebuild
        with pytest.raises(InvalidArgument, match="no such label"):
            kb.labels(kind="cooking")


def test_a_new_claim_is_labelled_and_its_page_rerendered(tmp_path):
    with ws(tmp_path) as kb:
        kb.compile()
        write_files(tmp_path / "knowledge", {"server.md": DOC + "\nThe Workers option is deprecated.\n"})
        CALLS.clear()
        rep = kb.compile()
        assert rep.counts["claims_labelled"] == 1 and CALLS.count("label") == 1
        assert "- The Workers option is deprecated. [^C" in page(tmp_path, "workers")


def test_dry_run_counts_label_calls(tmp_path):
    with ws(tmp_path) as kb:
        plan = kb.plan()
        assert plan.planned_llm_calls["label"] == 1 and "label" not in CALLS


def test_changing_the_schema_labels_again_and_rerenders(tmp_path):
    kb = ws(tmp_path)
    kb.compile()
    kb = reconfigure(kb, tmp_path, labels='preset = "code"\n\n[[labels.kinds]]\nname = "deprecation"\n'
                                          'description = "Removed soon."\nsection = "Going away"\n')
    CALLS.clear()
    rep = kb.compile()
    assert CALLS.count("label") == 1 and rep.counts["claims_labelled"] == 4  # the prompt changed: labelled again
    assert "## Going away" in page(tmp_path) and "## Deprecated" not in page(tmp_path)
    # Only a section heading changed: nothing is labelled again, the pages re-render.
    kb = reconfigure(kb, tmp_path, labels='preset = "code"\n\n[[labels.kinds]]\nname = "deprecation"\n'
                                          'description = "Removed soon."\nsection = "On the way out"\n')
    CALLS.clear()
    kb.compile()
    assert "label" not in CALLS and "## On the way out" in page(tmp_path)
    kb = reconfigure(kb, tmp_path, labels="")  # off: the sections go
    kb.compile()
    assert "## On the way out" not in page(tmp_path) and kb.labels().mode == "off"
    kb.close()


def test_max_calls_leaves_the_rest_for_the_next_compile(tmp_path):
    with ws(tmp_path, labels='preset = "code"\nbatch = 1\nmax_calls = 1') as kb:
        rep = kb.compile()
        assert CALLS.count("label") == 1 and rep.counts["claims_label_pending"] == 3
        assert any("left for the next compile" in n for n in rep.notes)
        res = kb.labels()
        assert res.by_model == 1 and res.by_rules == 3
        for _ in range(3):
            kb.compile()
        assert kb.labels().by_model == 4 and kb.compile().status == "noop"


def test_a_failed_model_call_falls_back_to_the_patterns(tmp_path):
    kb = ws(tmp_path, stub="fail")
    rep = kb.compile()
    assert rep.status == "committed" and rep.counts["claims_label_pending"] == 4
    assert any("model call failed" in n for n in rep.notes)
    assert "## Deprecated" in page(tmp_path)  # by the patterns
    assert kb.labels().by_rules == 4
    kb = reconfigure(kb, tmp_path)  # the model is back: the next compile labels them
    CALLS.clear()
    rep = kb.compile()
    assert rep.counts["claims_labelled"] == 4 and kb.labels().by_model == 4
    kb.close()


def test_llm_mode_needs_an_llm_provider(tmp_path):
    with ws(tmp_path, provider="heuristic", labels='preset = "code"\nmode = "llm"') as kb:
        with pytest.raises(InvalidArgument, match="needs an LLM provider"):
            kb.compile()


def test_another_provider_labels_what_the_heuristic_extracted(tmp_path):
    with ws(tmp_path, provider="heuristic", labels='preset = "code"\nprovider = "custom"') as kb:
        rep = kb.compile()
        assert CALLS == ["label"] and rep.counts["claims_labelled"] >= 1  # no extraction or page calls
        res = kb.labels()
        assert res.mode == "llm" and res.by_model >= 1 and res.by_rules == 0
        CALLS.clear()
        assert kb.compile().status == "noop" and CALLS == []
        assert kb.verify(against_full=True, allow_cost=True).equal_to_full_rebuild


# ---------------------------------------------------------------- CLI, REST, MCP


def test_cli_rest_and_mcp(tmp_path):
    runner = CliRunner()
    with ws(tmp_path) as kb:
        kb.compile()
    out = runner.invoke(app, ["labels", "-w", str(tmp_path)]).output
    assert "Labelled by the model." in out and "deprecation 1" in out
    out = runner.invoke(app, ["labels", "-w", str(tmp_path), "--relation", "replaced by"]).output
    assert "Reload replaced by Watchfiles" in out and "server.md" in out
    data = json.loads(runner.invoke(app, ["labels", "-w", str(tmp_path), "-k", "default", "--json"]).output)
    assert data["total"] == 1 and data["claims"][0]["kinds"] == ["default"]

    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from dakc.api import create_app

    client = TestClient(create_app(tmp_path), base_url="http://localhost")
    assert client.get("/labels", params={"kind": "deprecation"}).json()["total"] == 1
    assert client.get("/labels", params={"kind": "cooking"}).status_code in (400, 404, 422)

    pytest.importorskip("mcp")
    from tests.integration.test_mcp_server import create_server, session

    [res] = session(create_server(tmp_path, read_only=True), ("labels", {"kind": "deprecation"}))
    assert not res.is_error and json.loads(res.content[0].text)["total"] == 1
