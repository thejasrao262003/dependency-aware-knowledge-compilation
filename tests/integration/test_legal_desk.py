"""The hearing desk (/legal): statement kinds, case treatment, and model readings.

A stub client stands in for the model (no network): it extracts one claim per sentence with
the case names in it, and answers the hearing desk's readings prompt from fixed rules, so the
tests can tell the model's readings from the wording rules'.
"""

from __future__ import annotations

import json
import re

import pytest
from typer.testing import CliRunner

from dakc.cli import app
from dakc.kb import KnowledgeBase
from dakc.legal import index_for, read_statement, treatment_of
from dakc.legal_readings import SYSTEM as LEGAL_SYSTEM
from dakc.legal_readings import Cache, Settings, model_of, read, valid
from dakc.providers.llm import EXTRACT_SYSTEM, Completion, ProviderError
from dakc.workspace import Config, Workspace

from tests.conftest import write_files

NAZ = "Naz Foundation v. Government of NCT of Delhi"
KOUSHAL = "Suresh Kumar Koushal v. Naz Foundation"
DOCS = {
    "judgments/naz.md": f"""# {NAZ} (Delhi High Court, 2 July 2009)

Bench: A.P. Shah, S. Muralidhar
Author: A.P. Shah

## Judgment

1. The petitioners argued that Section 377 of the Indian Penal Code violates Article 21 of the Constitution.

2. The Court held that Section 377 of the Indian Penal Code is unconstitutional for consenting adults.
""",
    "judgments/koushal.md": f"""# {KOUSHAL} (Supreme Court of India, 11 December 2013)

Bench: G.S. Singhvi, S.J. Mukhopadhaya
Author: G.S. Singhvi

## Judgment

1. The respondents submitted that {NAZ} was correctly decided.

2. The view taken in {NAZ} is not sustainable.

3. Section 377 of the Indian Penal Code does not suffer from unconstitutionality.
""",
}

CALLS: list[str] = []  # "extract" | "legal" | "other", per call of every stub client


class Stub:
    """A model client: extraction by sentence, hearing-desk readings by fixed rules."""

    def __init__(self, legal: str = "ok"):
        self.legal = legal  # ok | fail | garbage
        self.fingerprint = "stub:1"

    def complete(self, system: str, user: str, json_schema: dict | None = None) -> Completion:
        if system == EXTRACT_SYSTEM:
            CALLS.append("extract")
            claims = []
            for n, sent in re.findall(r"^\[(\d+)\] (.+)$", user, re.M):
                ents = [c for c in (KOUSHAL, NAZ) if c in sent] or (["Section 377"] if "377" in sent else ["Bench"])
                claims.append({"text": sent, "entities": ents, "sentences": [int(n)]})
            return Completion(json.dumps({"claims": claims}), 10, 10)
        if system == LEGAL_SYSTEM:
            CALLS.append("legal")
            if self.legal == "fail":
                raise ProviderError("stub: the model is down")
            if self.legal == "garbage":
                return Completion("no JSON here", 5, 5)
            items = []
            for line in user.splitlines():
                if not line.startswith("{"):
                    continue
                item = json.loads(line)
                s, labels = item["sentence"], {v.replace(" (this judgment)", ""): k for k, v in item["cases"].items()}
                out = {"n": item["n"], "kind": "statement", "speaker": "", "court": "none", "cited": "", "treatments": []}
                if "submitted" in s or "argued" in s:
                    out.update(kind="submission", speaker="the parties")
                elif "not sustainable" in s and NAZ in labels:
                    out.update(kind="holding", speaker="the Court", court="this",
                               treatments=[{"case": labels[NAZ], "treatment": "reversed", "by": "this"}])
                elif "does not suffer" in s or "held" in s:
                    out.update(kind="holding", speaker="the Court", court="this")
                items.append(out)
            return Completion(json.dumps({"items": items}), 50, 20)
        CALLS.append("other")
        return Completion("A short page [^C1].", 5, 5)


def make_stub(legal: str = "ok") -> Stub:
    return Stub(legal)


def workspace(tmp_path, legal: dict | None = None, stub: str = "ok") -> KnowledgeBase:
    write_files(tmp_path / "knowledge", DOCS)
    ws = Workspace.init(tmp_path)
    ws.config.provider = "custom"
    ws.config.provider_options = {"custom": {"factory": "tests.integration.test_legal_desk:make_stub",
                                             "options": {"legal": stub}}}
    ws.config.legal = dict(legal or {})
    return KnowledgeBase(ws)


def statement(ix, fragment: str):
    return next(st for st in ix.statements.values() if fragment in st.text)


@pytest.fixture(autouse=True)
def _reset_calls():
    CALLS.clear()


# ---------------------------------------------------------------- wording rules


def test_read_statement_kinds():
    assert read_statement("Indu Malhotra J. held that Section 377 is arbitrary.").kind == "holding"
    assert read_statement("The ASG submitted that the matter be left to Parliament.").kind == "submission"
    assert read_statement("Bentham argued that the law should be codified.").kind == "view"
    assert read_statement("Section 377 was enacted in 1860.").kind == "statement"
    r = read_statement("According to the petitioners, the provision is vague.")
    assert (r.kind, r.speaker) == ("submission", "the petitioners")


def test_treatment_of_picks_the_strongest_verb():
    assert treatment_of("The Court overruled Koushal and relied on Puttaswamy.")[0] == "overruled"
    assert treatment_of("Naz was set aside.")[0] == "reversed"
    assert treatment_of("Koushal was wrongly decided.")[0] == "doubted"
    assert treatment_of("Section 377 was enacted in 1860.") is None


# ---------------------------------------------------------------- settings


def _ws(tmp_path, provider: str, legal: dict) -> Workspace:
    return Workspace(tmp_path, Config(provider=provider, legal=legal))


def test_settings_follow_the_provider(tmp_path):
    assert Settings.of(_ws(tmp_path, "heuristic", {})).mode == "rules"
    assert Settings.of(_ws(tmp_path, "mock", {"heuristics": "auto"})).mode == "rules"
    s = Settings.of(_ws(tmp_path, "claude-code", {}))
    assert (s.mode, s.provider, s.configured) == ("llm", "claude-code", "auto")
    assert Settings.of(_ws(tmp_path, "claude-code", {"heuristics": "rules"})).mode == "rules"
    assert Settings.of(_ws(tmp_path, "heuristic", {"heuristics": "llm", "provider": "claude"})).provider == "anthropic"


def test_settings_say_why_the_model_is_not_used(tmp_path):
    s = Settings.of(_ws(tmp_path, "heuristic", {"heuristics": "llm"}))
    assert s.mode == "rules" and "needs an LLM provider" in s.note
    with pytest.raises(ValueError, match="heuristics"):
        Settings.of(_ws(tmp_path, "heuristic", {"heuristics": "sometimes"}))
    with pytest.raises(ValueError, match="batch"):
        Settings.of(_ws(tmp_path, "claude-code", {"batch": 0}))


def test_valid_checks_every_field():
    labels = {"C1": "naz", "C2": "koushal"}
    assert valid({"kind": "ruling"}, labels) is None
    assert valid("holding", labels) is None
    r = valid({"kind": "Holding", "speaker": "x" * 200, "court": "elsewhere", "cited": "C9",
               "treatments": [{"case": "C1", "treatment": "overruled", "by": "C3"},
                              {"case": "C7", "treatment": "overruled", "by": "this"},
                              {"case": "C2", "treatment": "praised", "by": "this"}]}, labels)
    assert r == {"kind": "holding", "speaker": "x" * 90, "court": "none", "cited": "",
                 "treatments": [{"case": "C1", "treatment": "overruled", "by": ""}]}
    assert model_of("legal-readings/1:claude-code:haiku:abc123") == "claude-code:haiku"


# ---------------------------------------------------------------- the desk, by wording and by the model


def test_rules_when_configured(tmp_path):
    with workspace(tmp_path, {"heuristics": "rules"}) as kb:
        kb.compile()
        ix = index_for(kb)
        assert ix.readings_fp == "" and CALLS.count("legal") == 0
        assert {st.read_by for st in ix.statements.values()} == {"wording"}
        st = statement(ix, "not sustainable")
        assert st.kind == "statement" and st.card(ix)["read_by"] == "wording"
        naz, koushal = ix.case_of_name[NAZ], ix.case_of_name[KOUSHAL]
        assert {(e.src, e.dst, e.treatment) for e in ix.edges} == {(koushal, naz, "referred to")}
        assert read(kb)["calls_planned"] == 0


def test_model_readings_with_an_llm_provider(tmp_path):
    with workspace(tmp_path) as kb:  # heuristics = "auto" and an LLM provider: the model reads
        kb.compile()
        before = index_for(kb)
        assert before.readings_fp.startswith("legal-readings/1:stub:1:")
        assert all(st.read_by == "wording" for st in before.statements.values())  # nothing read yet
        plan = read(kb, dry_run=True)
        assert plan["mode"] == "llm" and plan["pending"] == len(before.statements) and CALLS.count("legal") == 0
        assert plan["calls_planned"] == 2  # one batch per document

        res = read(kb)
        assert res["read"] == len(before.statements) and res["failed"] == 0 and res["calls"] == 2
        ix = index_for(kb)
        assert ix is not before and all(st.read_by == "model" for st in ix.statements.values())
        st = statement(ix, "not sustainable")
        assert (st.kind, st.speaker) == ("holding", "the Court") and st.card(ix)["read_by"] == "model"
        assert statement(ix, "does not suffer").kind == "holding"  # the rules say "statement"
        naz, koushal = ix.case_of_name[NAZ], ix.case_of_name[KOUSHAL]
        assert (koushal, naz, "reversed") in {(e.src, e.dst, e.treatment) for e in ix.edges}
        assert ix.adverse[naz] == f"reversed by {KOUSHAL}"

        # Cached: a second run, and a new process's index, call nothing.
        calls = CALLS.count("legal")
        assert read(kb)["calls_planned"] == 0 and CALLS.count("legal") == calls
    with KnowledgeBase.open(tmp_path) as kb2:
        kb2.workspace.config.provider, kb2.workspace.config.provider_options = "custom", kb.workspace.config.provider_options
        assert all(st.read_by == "model" for st in index_for(kb2).statements.values())


def test_a_changed_statement_is_read_again(tmp_path):
    with workspace(tmp_path) as kb:
        kb.compile()
        read(kb)
        write_files(tmp_path / "knowledge", {"judgments/koushal.md": DOCS["judgments/koushal.md"].replace(
            "does not suffer from unconstitutionality.", "does not suffer from unconstitutionality on any ground.")})
        kb.compile()
        plan = read(kb, dry_run=True)
        assert plan["pending"] == 1 and plan["calls_planned"] == 1
        assert statement(index_for(kb), "on any ground").read_by == "wording"
        read(kb)
        assert statement(index_for(kb), "on any ground").read_by == "model"


@pytest.mark.parametrize("mode", ["fail", "garbage"])
def test_a_failed_model_leaves_the_rules(tmp_path, mode):
    with workspace(tmp_path, stub=mode) as kb:
        kb.compile()
        res = read(kb)
        assert res["read"] == 0 and res["failed"] == len(index_for(kb).statements) and res["errors"]
        ix = index_for(kb)
        assert all(st.read_by == "wording" for st in ix.statements.values())
        assert statement(ix, "not sustainable").kind == "statement"
        assert Cache(kb.workspace.state_dir).count(ix.readings_fp) == 0


def test_max_calls_and_batch(tmp_path):
    with workspace(tmp_path, {"batch": 1, "max_calls": 2}) as kb:
        kb.compile()
        n = len(index_for(kb).statements)
        assert read(kb, dry_run=True)["calls_planned"] == 2
        assert read(kb)["read"] == 2
        assert read(kb, dry_run=True)["pending"] == n - 2


def test_a_separate_provider_for_readings(tmp_path):
    """[legal] provider: the compile uses one provider, the readings another."""
    write_files(tmp_path / "knowledge", DOCS)
    ws = Workspace.init(tmp_path)
    ws.config.provider_options = {"custom": {"factory": "tests.integration.test_legal_desk:make_stub"}}
    ws.config.legal = {"heuristics": "llm", "provider": "custom"}
    with KnowledgeBase(ws) as kb:
        kb.compile()  # heuristic extraction: no model call
        assert CALLS == []
        assert read(kb)["read"] == len(index_for(kb).statements) and set(CALLS) == {"legal"}


# ---------------------------------------------------------------- CLI and API


def test_cli_legal(tmp_path):
    runner = CliRunner()
    write_files(tmp_path / "knowledge", DOCS)
    (tmp_path / "dakc.toml").write_text(
        '[dakc]\nsource_dir = "knowledge"\nprovider = "custom"\n\n[provider.custom]\n'
        'factory = "tests.integration.test_legal_desk:make_stub"\n', encoding="utf-8")
    assert runner.invoke(app, ["compile", "-w", str(tmp_path)]).exit_code == 0
    r = runner.invoke(app, ["legal", "-w", str(tmp_path), "--dry-run"])
    assert r.exit_code == 0 and "to read in 2 call(s)" in r.output and CALLS.count("legal") == 0
    r = runner.invoke(app, ["legal", "-w", str(tmp_path), "--json"])
    assert r.exit_code == 0 and json.loads(r.output)["calls"] == 2
    assert "0 to read" in runner.invoke(app, ["legal", "-w", str(tmp_path)]).output
    (tmp_path / "dakc.toml").write_text('[dakc]\nsource_dir = "knowledge"\n\n[legal]\nheuristics = "llm"\n', encoding="utf-8")
    r = runner.invoke(app, ["legal", "-w", str(tmp_path)])
    assert r.exit_code == 2 and '[legal] heuristics = "llm" needs an LLM provider' in r.output
    (tmp_path / "dakc.toml").write_text('[dakc]\nsource_dir = "knowledge"\n', encoding="utf-8")
    r = runner.invoke(app, ["legal", "-w", str(tmp_path)])
    assert r.exit_code == 0 and "[legal] heuristics = auto" in r.output
    (tmp_path / "dakc.toml").write_text('[dakc]\nsource_dir = "knowledge"\n\n[legal]\nheuristics = "often"\n', encoding="utf-8")
    r = runner.invoke(app, ["legal", "-w", str(tmp_path)])
    assert r.exit_code == 2 and "[legal] heuristics must be one of" in r.output


def test_api_reports_how_statements_were_read(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from dakc.api import create_app

    write_files(tmp_path / "knowledge", DOCS)
    (tmp_path / "dakc.toml").write_text(
        '[dakc]\nsource_dir = "knowledge"\nprovider = "custom"\n\n[provider.custom]\n'
        'factory = "tests.integration.test_legal_desk:make_stub"\n', encoding="utf-8")
    with KnowledgeBase.open(tmp_path) as kb:
        kb.compile()
        read(kb)  # read up front, so the app's start-up pass finds nothing to read
    with TestClient(create_app(tmp_path), base_url="http://localhost") as client:
        m = client.get("/legal/api/matter").json()
        r = m["readings"]
        assert (r["mode"], r["provider"], r["model"], r["by_wording"]) == ("llm", "custom", "stub:1", 0)
        assert r["by_model"] == m["totals"]["statements"] and len(m["judgments"]) == 2
        hits = client.get("/legal/api/authority", params={"q": "sustainable"}).json()
        cards = [c for g in hits["groups"].values() for c in g]
        assert cards and all(c["read_by"] == "model" for c in cards)
        prec = client.get("/legal/api/precedents").json()
        assert any(e["treatment"] == "reversed" for e in prec["edges"])
        assert client.get("/legal/").status_code == 200
