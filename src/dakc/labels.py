"""Labels: what kind of statement each claim is, and how the things it names relate.

You define the kinds and relations that matter for your documents in ``dakc.toml``, or
start from a preset (``code``, ``legal``, ``policy``, ``research``, ``decisions``)::

    [labels]
    preset = "code"
    # mode = "auto"      # auto: the model with an LLM provider, the patterns otherwise | llm | rules | off
    # batch = 25         # claims per model call
    # max_calls = 0      # model calls per compile; 0: no limit (the rest are labelled at the next compile)

    [[labels.kinds]]
    name = "breaking change"
    description = "A change that breaks existing code or configuration."
    patterns = ['\\bbreaking change\\b', '\\bno longer\\b']   # the rules (regular expressions)
    section = "Breaking changes"                               # list these claims on their pages

    [[labels.relations]]
    name = "replaced by"
    description = "The first is replaced by, or deprecated in favour of, the second."
    patterns = ['\\breplaced by\\b']

Each claim is labelled once: with an LLM provider the model reads it (its text and the
entities it names), several claims per call, and the label is cached by the claim and the
labeller's fingerprint, so an unchanged claim is never labelled twice and a changed schema
or model labels again. Without an LLM provider, or where a model call failed, the
``patterns`` decide: a claim has a kind when any of its patterns matches, and a relation
when a pattern matches between two of the entities it names.

A kind with a ``section`` gets a section on every page with such claims, listing them with
their citations (a deterministic index, like History; no extra model call). Labels are
also listed by ``dakc labels``, ``kb.labels()``, ``GET /labels`` and the MCP ``labels`` tool.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from dakc.hashing import entity_key, h, h_obj

MODES = ("auto", "llm", "rules", "off")
DETERMINISTIC = ("heuristic", "mock")
CACHE_PREFIX = "label:"


@dataclass(frozen=True)
class Kind:
    name: str
    description: str
    patterns: tuple[str, ...] = ()
    section: str = ""


@dataclass(frozen=True)
class Relation:
    name: str
    description: str
    patterns: tuple[str, ...] = ()


def _k(name: str, description: str, patterns: list[str], section: str = "") -> Kind:
    return Kind(name, description, tuple(patterns), section)


def _r(name: str, description: str, patterns: list[str]) -> Relation:
    return Relation(name, description, tuple(patterns))


PRESETS: dict[str, tuple[tuple[Kind, ...], tuple[Relation, ...]]] = {
    "code": ((
        _k("default", 'States a default value or default behaviour ("defaults to 8000", "by default ...").',
           [r"\bdefaults? to\b", r"\bby default\b", r"\bthe default (?:value )?is\b", r"\bthe default (?:one|response|behaviou?r)\b",
            r"\b(?:has|with|give it|gets?) a default (?:value )?of\b",
            r"\bif you (?:do not|don't) (?:declare|provide|specify|set|pass|give)\b"]),
        _k("requirement", 'States what must be true or done: a requirement, a prerequisite, a supported version '
           '("requires Python 3.9 or later", "must be set").',
           [r"\brequires?\b", r"\brequired (?:to|for|by)\b", r"\bis required\b", r"\bmust\b", r"(?<!n\'t )(?<!not )\bhave to\b",
            r"(?<!when )(?<!if )(?<!maybe )\byou need to\b", r"(?:^\W*|\byou (?:will )?|\bto )make sure\b", r"\bat least (?:version |v)?\d",
            r"\bor (?:later|above|higher|newer)\b", r"\bprerequisites?\b"]),
        _k("deprecation", "Says that something is deprecated, discouraged or will be removed.",
           [r"\b(?:is|are|been|now) deprecated\b", r"\bdeprecated in favou?r\b", r"^\W*(?:///\s*warning\s*\|\s*)?deprecated\b",
            r"\bwill be removed\b", r"\b(?:was|were|been|is|are) removed\b", r"\bremoved in\b", r"\bdiscouraged\b",
            r"\bobsolete\b"], "Deprecated"),
        _k("warning", 'Warns of a pitfall, a security risk or surprising behaviour ("do not", "never", "be careful").',
           [r"^\W*(?:but |and |so )?(?:do not|don't|never)\b(?![^.]*\?)", r"\byou (?:should not|shouldn't|must not)\b",
            r"\b(?:be careful|caution|beware|watch out|pitfall|insecure|unsafe|security risk)\b",
            r"\bplain(?:text)? passwords?\b", r"\bmake sure (?:not|to not)\b"], "Warnings"),
        _k("limitation", "States a limitation: something that is not supported or not possible.",
           [r"\b(?:not supported|unsupported|does not support|doesn't support|no longer supported|dropped support|stopped support)\b",
            r"\b(?:cannot|can't|can not|can only)\b", r"\bnot (?:possible|allowed)\b",
            r"\b(?:will|would) (?:raise an error|fail|get an error)\b", r"\bonly (?:works?|be|one\b(?! of))",
            r"\bno built-in\b", r"\b(?:won't|will not) (?:be )?(?:automatically )?(?:check|document|convert|validat|work|support)"]),
    ), (
        _r("replaced by", "The first is replaced by, or deprecated in favour of, the second.",
           [r"\breplaced by\b", r"\bin favou?r of\b", r"\bsuperseded by\b"]),
        _r("requires", "The first requires or depends on the second.",
           [r"\brequires?\b", r"\bdepends on\b"]),
        _r("part of", "The first is a part or a component of the second.",
           [r"\bis (?:a )?part of\b", r"\bcomponents? of\b", r"\bbelongs to\b"]),
    )),
    "legal": ((
        _k("holding", "What a court decided or declared: the law it laid down or the outcome.",
           [r"\b(?:held|holds|declared|struck down|read down|set aside|upheld)\b"], "Holdings"),
        _k("observation", "A court's or a judge's reasoning or remark that is not the decision itself.",
           [r"\b(?:observed|noted|remarked|stated|reasoned)\b"]),
        _k("submission", "What a party, counsel, an intervener or the amicus argued or submitted.",
           [r"\b(?:argued|submitted|contended|urged|pleaded|averred)\b"]),
        _k("view", "The opinion of someone who is not a court or a party: a scholar, a commission, a commentator.", []),
    ), (
        _r("overruled", "The first case overruled the second.", [r"\boverrul(?:ed|es|ing)\b"]),
        _r("reversed", "The first case reversed or set aside the second on appeal.", [r"\brevers(?:ed|es)\b", r"\bset aside\b"]),
        _r("distinguished", "The first case distinguished the second.", [r"\bdistinguish(?:ed|es)\b"]),
        _r("relied on", "The first case relied on, followed or applied the second.",
           [r"\brel(?:ied|ies) (?:up)?on\b", r"\bfollow(?:ed|s)\b", r"\bappl(?:ied|ies)\b"]),
    )),
    "policy": ((
        _k("obligation", "Says that someone must or shall do something.", [r"\b(?:must|shall|is required to|are required to)\b"],
           "Obligations"),
        _k("prohibition", "Says that something must not be done or is not allowed.",
           [r"\b(?:must not|shall not|may not|prohibited|not allowed|not permitted|forbidden)\b"], "Prohibitions"),
        _k("permission", "Says that something may be done or is allowed.", [r"\b(?:may|is allowed to|are permitted to|can)\b"]),
        _k("definition", "Defines a term.", [r"\b(?:means|is defined as|refers to)\b"]),
    ), (
        _r("amends", "The first amends the second.", [r"\bamend(?:s|ed)\b"]),
        _r("supersedes", "The first supersedes or replaces the second.", [r"\bsupersed(?:es|ed)\b", r"\breplac(?:es|ed)\b"]),
        _r("applies to", "The first applies to the second.", [r"\bappl(?:y|ies) to\b"]),
    )),
    "research": ((
        _k("finding", "A result the work reports.", [r"\b(?:found|find|shows?|showed|demonstrat(?:es|ed)|results? in)\b"], "Findings"),
        _k("hypothesis", "Something proposed or expected but not established.", [r"\b(?:hypothes|we expect|propose[sd]?)\b"]),
        _k("method", "How the work was done: data, procedure, setup.", [r"\b(?:we used|was measured|were measured|dataset|procedure)\b"]),
        _k("limitation", "A limitation or threat to validity the work states.", [r"\blimitations?\b", r"\bdoes not generalize\b"]),
    ), (
        _r("supports", "The first supports the second.", [r"\bsupports?\b", r"\bconfirms?\b"]),
        _r("contradicts", "The first contradicts the second.", [r"\bcontradicts?\b", r"\brefutes?\b"]),
        _r("extends", "The first extends or builds on the second.", [r"\bextends?\b", r"\bbuilds on\b"]),
    )),
    "decisions": ((
        _k("decision", "A decision that was made.", [r"\b(?:decided|we will|agreed|chose|approved)\b"], "Decisions"),
        _k("action item", "Something someone is to do.", [r"\b(?:to do|todo|action item|will follow up|owner)\b"], "Action items"),
        _k("open question", "A question that is still open.", [r"\?\s*$", r"\b(?:open question|unclear|to be decided|tbd)\b"]),
    ), (
        _r("reverses", "The first decision reverses or replaces the second.", [r"\brevers(?:es|ed)\b", r"\breplac(?:es|ed)\b"]),
        _r("depends on", "The first depends on the second.", [r"\bdepends on\b", r"\bblocked by\b"]),
    )),
}

_NAME = re.compile(r"^[a-z][a-z0-9 _-]{0,40}$")


@dataclass(frozen=True)
class Settings:
    """``[labels]`` in dakc.toml."""

    mode: str = "auto"
    kinds: tuple[Kind, ...] = ()
    relations: tuple[Relation, ...] = ()
    batch: int = 25
    max_calls: int = 0
    preset: str = ""
    provider: str = ""  # another provider for labelling; "" means the workspace's

    @classmethod
    def from_config(cls, table: dict[str, Any] | None) -> Settings | None:
        """None when there is no ``[labels]`` table or ``mode = "off"``."""
        if not table:
            return None
        mode = str(table.get("mode", "auto")).lower()
        if mode not in MODES:
            raise ValueError(f'[labels] mode must be one of {", ".join(MODES)}, not {mode!r}')
        if mode == "off":
            return None
        preset = str(table.get("preset", "") or "")
        if preset and preset not in PRESETS:
            raise ValueError(f'[labels] preset must be one of {", ".join(PRESETS)}, not {preset!r}')
        kinds = {k.name: k for k in PRESETS[preset][0]} if preset else {}
        relations = {r.name: r for r in PRESETS[preset][1]} if preset else {}
        for t in table.get("kinds", ()):
            k = Kind(_name(t, "kinds"), str(t.get("description", "")).strip(), _patterns(t, "kinds"), str(t.get("section", "")))
            kinds[k.name] = k
        for t in table.get("relations", ()):
            r = Relation(_name(t, "relations"), str(t.get("description", "")).strip(), _patterns(t, "relations"))
            relations[r.name] = r
        if not kinds and not relations:
            raise ValueError('[labels] needs a preset or at least one [[labels.kinds]] or [[labels.relations]]')
        batch, max_calls = int(table.get("batch", 25)), int(table.get("max_calls", 0))
        if batch < 1 or max_calls < 0:
            raise ValueError("[labels] batch must be at least 1 and max_calls at least 0")
        provider = str(table.get("provider", "") or "")
        return cls(mode, tuple(kinds.values()), tuple(relations.values()), batch, max_calls, preset, provider)

    def resolve(self, provider: str) -> str:
        """"llm" or "rules" for a workspace whose provider is ``provider``."""
        if self.mode == "rules" or (self.mode == "auto" and provider in DETERMINISTIC):
            return "rules"
        if provider in DETERMINISTIC:
            raise ValueError(f'[labels] mode = "llm" needs an LLM provider; provider {provider!r} has no model')
        return "llm"

    @property
    def sections(self) -> list[tuple[str, str]]:
        """(kind, section heading) for kinds listed on pages, in order."""
        return [(k.name, k.section) for k in self.kinds if k.section]

    def schema(self) -> dict[str, Any]:
        return {"kinds": [[k.name, k.description, list(k.patterns)] for k in self.kinds],
                "relations": [[r.name, r.description, list(r.patterns)] for r in self.relations]}


def _name(t: dict[str, Any], table: str) -> str:
    name = str(t.get("name", "")).strip().lower()
    if not _NAME.match(name):
        raise ValueError(f"[[labels.{table}]] name must be lowercase words (letters, digits, spaces, - or _), not {name!r}")
    if not str(t.get("description", "")).strip():
        raise ValueError(f"[[labels.{table}]] {name!r} needs a description: it is what the model reads")
    return name


def _patterns(t: dict[str, Any], table: str) -> tuple[str, ...]:
    pats = t.get("patterns", ())
    if isinstance(pats, str):
        pats = [pats]
    out = []
    for p in pats:
        try:
            re.compile(p)
        except re.error as exc:
            raise ValueError(f"[[labels.{table}]] {t.get('name')!r}: invalid pattern {p!r}: {exc}") from exc
        out.append(str(p))
    return tuple(out)


# ---------------------------------------------------------------- labels

@dataclass(frozen=True)
class Label:
    kinds: tuple[str, ...] = ()
    relations: tuple[tuple[str, str, str], ...] = ()  # (from, relation, to), names as the claim gives them
    by: str = "rules"  # "model" | "rules"

    def to_json(self) -> dict[str, Any]:
        return {"kinds": list(self.kinds), "relations": [list(r) for r in self.relations], "by": self.by}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Label:
        return cls(tuple(d.get("kinds", ())), tuple(tuple(r) for r in d.get("relations", ())), d.get("by", "model"))  # type: ignore[misc]


def cache_key(fingerprint: str, claim_id: str, mentions: tuple[str, ...]) -> str:
    return f"{CACHE_PREFIX}{h(fingerprint)[:12]}:{claim_id}:{h(json.dumps(sorted(mentions)))[:8]}"


NEAR = 30  # a pattern relation's entities are at most this many characters from its words


class RulesLabeller:
    """Free and deterministic: each kind's and relation's patterns."""

    is_llm = False
    free = True

    def __init__(self, settings: Settings):
        self.settings = settings
        self.fingerprint = f"rules-labeller/2:{h_obj(settings.schema())[:12]}"
        self._kinds = [(k.name, [re.compile(p, re.I) for p in k.patterns]) for k in settings.kinds]
        self._rels = [(r.name, [re.compile(p, re.I) for p in r.patterns]) for r in settings.relations]

    def label_one(self, text: str, mentions: tuple[str, ...]) -> Label:
        kinds = tuple(name for name, rxs in self._kinds if any(rx.search(text) for rx in rxs))
        rels: list[tuple[str, str, str]] = []
        if len(mentions) >= 2 and self._rels:
            low = text.lower()
            at = sorted((i, m) for m in mentions if (i := low.find(m.lower())) >= 0)
            for name, rxs in self._rels:
                for rx in rxs:
                    mt = rx.search(text)
                    if not mt:
                        continue
                    before = [m for i, m in at if mt.start() - NEAR <= i + len(m) <= mt.start()]
                    after = [m for i, m in at if mt.end() <= i <= mt.end() + NEAR]
                    if before and after and entity_key(before[-1]) != entity_key(after[0]):
                        rels.append((before[-1], name, after[0]))
                        break
        return Label(kinds, tuple(dict.fromkeys(rels)), "rules")


def system_prompt(settings: Settings) -> str:
    kinds = "\n".join(f"- {k.name}: {k.description}" for k in settings.kinds) or "(none)"
    rels = "\n".join(f"- {r.name}: {r.description}" for r in settings.relations) or "(none)"
    return f"""You label claims taken from a knowledge base, with the kinds and relations defined below.
Kinds (a claim can have several, or none):
{kinds}
Relations (between two of the entities listed for a claim; "from" is the first in the description, "to" the second):
{rels}
For each numbered claim, return the kinds that apply to what the claim itself says, and its relations, with "from" and "to" spelled exactly as one of the claim's listed entities. A claim that fits no kind gets an empty list; a claim with no relation gets an empty list.
Respond only with JSON of the form {{"claims": [{{"n": 1, "kinds": ["..."], "relations": [{{"from": "...", "relation": "...", "to": "..."}}]}}]}}, one entry per claim with its number."""


def json_schema(settings: Settings) -> dict[str, Any]:
    kinds = [k.name for k in settings.kinds] or [""]
    rels = [r.name for r in settings.relations] or [""]
    return {
        "type": "object",
        "properties": {"claims": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "n": {"type": "integer"},
                "kinds": {"type": "array", "items": {"type": "string", "enum": kinds}},
                "relations": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"from": {"type": "string"}, "relation": {"type": "string", "enum": rels},
                                   "to": {"type": "string"}},
                    "required": ["from", "relation", "to"], "additionalProperties": False}},
            },
            "required": ["n", "kinds", "relations"], "additionalProperties": False}}},
        "required": ["claims"], "additionalProperties": False,
    }


@dataclass
class Labelled:
    labels: list[Label | None]  # per item, in order; None when the call failed
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0
    error: str = ""


@dataclass
class LLMLabeller:
    client: Any
    settings: Settings
    is_llm: bool = True
    free: bool = False
    fingerprint: str = field(init=False)

    def __post_init__(self) -> None:
        self._system = system_prompt(self.settings)
        self._schema = json_schema(self.settings)
        self.fingerprint = f"llm-labeller/1:{self.client.fingerprint}:{h(self._system + json.dumps(self._schema, sort_keys=True))[:10]}"

    def label(self, items: list[tuple[str, tuple[str, ...]]]) -> Labelled:
        """Labels for (claim text, entities) items. A failed call gives None for every item;
        an item the model left out gets an empty label (it found nothing to label)."""
        from dakc.providers.llm import JSON_REPAIR, ProviderError, _parse_json_object

        user = "Claims:\n\n" + "\n".join(
            f"[{i + 1}] {text}" + (f"\n    entities: {'; '.join(ms)}" if ms else "") for i, (text, ms) in enumerate(items))
        out = Labelled([None] * len(items))
        data: dict[str, Any] | None = None
        try:
            for attempt in range(2):
                c = self.client.complete(self._system, user if attempt == 0 else user + JSON_REPAIR, json_schema=self._schema)
                out.input_tokens, out.output_tokens, out.calls = (out.input_tokens + c.input_tokens,
                                                                  out.output_tokens + c.output_tokens, out.calls + 1)
                try:
                    data = _parse_json_object(c.text)
                    break
                except ProviderError:
                    if attempt == 1:
                        raise
        except ProviderError as exc:
            out.error = str(exc)[:300]
            return out
        kinds = {k.name for k in self.settings.kinds}
        rels = {r.name for r in self.settings.relations}
        answers: dict[int, Any] = {}
        for raw in (data or {}).get("claims") or ():
            if isinstance(raw, dict) and str(raw.get("n", "")).isdigit():
                answers[int(raw["n"])] = raw
        for i, (_, ms) in enumerate(items):
            raw = answers.get(i + 1) or {}
            names = {entity_key(m): m for m in ms}
            ks = tuple(dict.fromkeys(str(k).strip().lower() for k in raw.get("kinds") or () if str(k).strip().lower() in kinds))
            rs = []
            for r in raw.get("relations") or ():
                if not isinstance(r, dict):
                    continue
                a, name, b = names.get(entity_key(str(r.get("from", "")))), str(r.get("relation", "")).strip().lower(), \
                    names.get(entity_key(str(r.get("to", ""))))
                if a and b and name in rels and entity_key(a) != entity_key(b):
                    rs.append((a, name, b))
            out.labels[i] = Label(ks, tuple(dict.fromkeys(rs)), "model")
        return out


def make_labeller(settings: Settings, provider_name: str, client: Any | None) -> RulesLabeller | LLMLabeller:
    if settings.resolve(provider_name) == "rules" or client is None:
        return RulesLabeller(settings)
    return LLMLabeller(client, settings)
