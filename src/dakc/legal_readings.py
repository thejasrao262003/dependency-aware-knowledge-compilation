"""Model readings for the hearing desk: what kind of statement a sentence is, who says it, and
how it treats the cases it names.

The hearing desk (:mod:`dakc.legal`) reads every statement by its wording: the first
reporting verb gives its kind ("X held that" is a holding, "counsel submitted that" a
submission), and treatment verbs ("overruled", "relied on") with the position of the case
names give how cases are treated. Wording rules are free and fast but miss what a sentence
does not say in so many words. With an LLM provider configured, the model reads each
statement instead, and the rules remain for whatever the model has not read.

``dakc.toml``::

    [legal]
    heuristics = "auto"   # auto: the model when the provider is an LLM provider, rules otherwise
                          # llm: always the model (needs an LLM provider) | rules: never
    # provider = "claude-code"   # another provider for these readings; [provider.<name>] options apply
    # batch = 12                 # statements per model call
    # max_calls = 0              # model calls per run; 0: no limit

Readings are cached in ``.dakc/legal-readings.db``, keyed by the statement (its sentence,
DAKC's readings of it, its section, the cases it names, its document) and by the model and
prompt, so each statement is paid for once; a new or changed statement is read the next time.
A statement whose model call fails keeps its reading by the rules.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from dakc.hashing import h

log = logging.getLogger("dakc.legal")

MODES = ("auto", "llm", "rules")
DETERMINISTIC = ("heuristic", "mock")
DB_NAME = "legal-readings.db"

SYSTEM = """You classify statements a knowledge base took from legal documents (court judgments and commentary), for a lawyer preparing a hearing.
Each item gives the verbatim source sentence, the knowledge base's reading of it (one or more paraphrases), the section it is in, and the cases it names, each with a label such as C1. A case marked (this judgment) is the document's own decision.
For each item return:
- kind, one of:
  holding: the court decides or declares the law or the outcome ("We hold that", "Section 377 is read down", "The Court declared"). In commentary, a statement of what a court decided.
  observation: a court's or a judge's reasoning or remark that is not the decision itself; a court reporting what another court held.
  submission: what a party, counsel, an intervener or the amicus argued, submitted or contended.
  view: the opinion of someone the document reports who is not a court or a party: a scholar, a commission, a commentator, a witness.
  statement: a plain statement of fact, of events, or of what a law provides, reporting no one's view.
- speaker: who the statement attributes the view to, as the text names them ("Indu Malhotra J.", "the petitioners", "Bentham"); "" for a plain statement.
- court: for a holding or an observation, "this" when it is the document's own court or one of its judges, "other" when it is another court; "none" otherwise.
- cited: when court is "other", the label of the case whose decision is reported, if it is one of the item's cases; otherwise "".
- treatments: for each of the item's cases that the statement treats, {"case": label, "treatment": t, "by": who}. t is one of: overruled; reversed (set aside on appeal); doubted (said to be wrongly decided, not good law, per incuriam); distinguished; relied on (followed, applied, approved, affirmed); referred to (only mentioned). "by" is the label of the case whose court does the treating, "this" for the document's own court, or "" when the statement does not say. A case named in a submission is "referred to": a party asking for a case to be overruled does not overrule it.
Use only the labels given for the item. Respond only with JSON of the form {"items": [{"n": 1, "kind": "...", "speaker": "...", "court": "...", "cited": "...", "treatments": []}]}, one entry per item with its number."""

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "kind": {"type": "string", "enum": ["holding", "observation", "submission", "view", "statement"]},
                    "speaker": {"type": "string"},
                    "court": {"type": "string", "enum": ["this", "other", "none"]},
                    "cited": {"type": "string"},
                    "treatments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "case": {"type": "string"},
                                "treatment": {"type": "string", "enum": ["overruled", "reversed", "doubted", "distinguished",
                                                                         "relied on", "referred to"]},
                                "by": {"type": "string"},
                            },
                            "required": ["case", "treatment", "by"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["n", "kind", "speaker", "court", "cited", "treatments"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------- settings

@dataclass(frozen=True)
class Settings:
    """``[legal]`` resolved against the workspace's provider."""

    mode: str  # what is used: "llm" | "rules"
    configured: str  # what dakc.toml says: auto | llm | rules
    provider: str = ""  # the provider whose model reads, when mode is "llm"
    options: dict[str, Any] = field(default_factory=dict, compare=False)
    batch: int = 12
    max_calls: int = 0
    jobs: int = 4
    note: str = ""  # why the model is not used although asked for

    @classmethod
    def of(cls, workspace: Any) -> Settings:
        cfg = dict(getattr(workspace.config, "legal", {}) or {})
        configured = str(cfg.get("heuristics", "auto")).lower()
        if configured not in MODES:
            raise ValueError(f'[legal] heuristics must be one of {", ".join(MODES)}, not {configured!r}')
        batch, max_calls = int(cfg.get("batch", 12)), int(cfg.get("max_calls", 0))
        if batch < 1 or max_calls < 0:
            raise ValueError("[legal] batch must be at least 1 and max_calls at least 0")
        from dakc.providers import ALIASES

        name = str(cfg.get("provider") or workspace.config.provider)
        name = ALIASES.get(name, name)
        jobs = max(1, int(workspace.config.jobs))
        if configured == "rules":
            return cls("rules", configured, batch=batch, max_calls=max_calls, jobs=jobs)
        if name in DETERMINISTIC:
            note = "" if configured == "auto" else f'[legal] heuristics = "llm" needs an LLM provider; provider {name!r} has no model'
            return cls("rules", configured, batch=batch, max_calls=max_calls, jobs=jobs, note=note)
        options = dict(workspace.config.provider_options.get(name, {}))
        if name == "custom" and options.get("path"):
            options["path"] = str((workspace.root / options["path"]).resolve())
        return cls("llm", configured, name, options, batch, max_calls, jobs)

    def client(self) -> Any:
        from dakc.providers import make_client

        return make_client(self.provider, self.options)


def fingerprint(client: Any) -> str:
    return f"legal-readings/1:{client.fingerprint}:{h(SYSTEM + json.dumps(SCHEMA, sort_keys=True))[:10]}"


def model_of(fp: str) -> str:
    """The client fingerprint inside a readings fingerprint (the model that read)."""
    return fp.split(":", 1)[1].rsplit(":", 1)[0] if fp.count(":") >= 2 else ""


# ---------------------------------------------------------------- items

def context_of(ix: Any, doc_id: str) -> str:
    """The document line the model reads a statement against."""
    d = ix.docs[doc_id]
    if d.judgment:
        j = d.judgment
        bench = ", ".join(j.get("bench") or ())
        return f"Judgment: {j['name']} ({j['court']}, {j['date']})" + (f". Bench: {bench}" if bench else "")
    return f"Document (not a judgment): {d.title}"


def item_of(ix: Any, st: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """The model's input for one statement, and its case labels (label -> case id)."""
    own = ix.docs[st.doc].case
    ids = list(dict.fromkeys(([own] if own else []) + list(st.cases)))
    labels = {f"C{i + 1}": cid for i, cid in enumerate(ids)}
    cases = {lab: ix.cases[cid].name + (" (this judgment)" if cid == own else "") for lab, cid in labels.items()}
    readings = list(dict.fromkeys([st.text, *st.readings]))
    item = {"sentence": st.quote or st.text, "reading": readings, "section": st.heading, "cases": cases}
    return item, labels


def key_of(fp: str, context: str, item: dict[str, Any]) -> str:
    return h(fp + "\n" + context + "\n" + json.dumps(item, sort_keys=True, ensure_ascii=False))


def valid(raw: Any, labels: dict[str, str]) -> dict[str, Any] | None:
    """A model answer for one item, checked and normalised; None when unusable."""
    from dakc.legal import KINDS, TREATMENTS

    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind", "")).strip().lower()
    if kind not in KINDS:
        return None
    court = str(raw.get("court", "none")).strip().lower()
    court = court if court in ("this", "other") else "none"
    cited = str(raw.get("cited", "")).strip()
    treatments = []
    for t in raw.get("treatments") or ():
        if not isinstance(t, dict):
            continue
        case, name = str(t.get("case", "")).strip(), str(t.get("treatment", "")).strip().lower()
        by = str(t.get("by", "")).strip()
        if case in labels and name in TREATMENTS:
            treatments.append({"case": case, "treatment": name, "by": by if by in labels or by == "this" else ""})
    return {"kind": kind, "speaker": str(raw.get("speaker", "")).strip()[:90], "court": court,
            "cited": cited if cited in labels else "", "treatments": treatments}


# ---------------------------------------------------------------- cache

class Cache:
    """Model readings on disk, one row per statement key and fingerprint."""

    def __init__(self, state_dir: Path):
        state_dir.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(state_dir / DB_NAME, timeout=30)
        self.conn.execute("CREATE TABLE IF NOT EXISTS readings (key TEXT PRIMARY KEY, fp TEXT NOT NULL, reading TEXT NOT NULL, "
                          "at REAL NOT NULL)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS readings_fp ON readings (fp)")
        self.conn.commit()

    def load(self, fp: str) -> dict[str, dict[str, Any]]:
        return {k: json.loads(r) for k, r in self.conn.execute("SELECT key, reading FROM readings WHERE fp = ?", (fp,))}

    def count(self, fp: str) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM readings WHERE fp = ?", (fp,)).fetchone()[0]

    def put(self, fp: str, rows: list[tuple[str, dict[str, Any]]]) -> None:
        now = time.time()
        self.conn.executemany("INSERT OR REPLACE INTO readings (key, fp, reading, at) VALUES (?, ?, ?, ?)",
                              [(k, fp, json.dumps(r, sort_keys=True), now) for k, r in rows])
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


# ---------------------------------------------------------------- the model pass

_STATUS: dict[str, dict[str, Any]] = {}
_STATUS_LOCK = threading.Lock()


def status(state_dir: Path) -> dict[str, Any]:
    """The model pass of this process for a workspace: running, done, failed, calls, error."""
    with _STATUS_LOCK:
        return dict(_STATUS.get(str(state_dir), {}))


def _set_status(state_dir: Path, **kw: Any) -> None:
    with _STATUS_LOCK:
        _STATUS.setdefault(str(state_dir), {}).update(kw)


def pending(ix: Any) -> list[Any]:
    """Statements the model has not read under the current fingerprint."""
    return [st for st in ix.statements.values() if st.read_by != "model"]


def batches(ix: Any, items: list[Any], size: int) -> list[list[Any]]:
    """Statements grouped by document, ``size`` per call."""
    by_doc: dict[str, list[Any]] = {}
    for st in items:
        by_doc.setdefault(st.doc, []).append(st)
    return [sts[i:i + size] for sts in by_doc.values() for i in range(0, len(sts), size)]


def _prompt(ix: Any, sts: list[Any]) -> tuple[str, list[tuple[str, dict[str, str]]]]:
    context = context_of(ix, sts[0].doc)
    lines, keyed = [context, ""], []
    for n, st in enumerate(sts, 1):
        item, labels = item_of(ix, st)
        keyed.append((key_of(ix.readings_fp, context, item), labels))
        lines.append(json.dumps({"n": n, **item}, ensure_ascii=False))
    return "\n".join(lines) + "\n\nClassify every item.", keyed


def _call(client: Any, ix: Any, sts: list[Any]) -> tuple[list[tuple[str, dict[str, Any]]], int, int, int]:
    from dakc.providers.llm import JSON_REPAIR, ProviderError, _parse_json_object

    user, keyed = _prompt(ix, sts)
    tin = tout = calls = 0
    data: dict[str, Any] = {}
    for attempt in range(2):
        c = client.complete(SYSTEM, user if attempt == 0 else user + JSON_REPAIR, json_schema=SCHEMA)
        tin, tout, calls = tin + c.input_tokens, tout + c.output_tokens, calls + 1
        try:
            data = _parse_json_object(c.text)
            break
        except ProviderError:
            if attempt == 1:
                raise
    answers = {}
    for raw in data.get("items") or ():
        if isinstance(raw, dict) and str(raw.get("n", "")).isdigit():
            answers[int(raw["n"])] = raw
    rows = []
    for n, (key, labels) in enumerate(keyed, 1):
        r = valid(answers.get(n), labels)
        if r is not None:
            rows.append((key, r))
    return rows, tin, tout, calls


def read(kb: Any, settings: Settings | None = None, *, dry_run: bool = False,
         progress: Callable[[int, int], None] | None = None) -> dict[str, Any]:
    """Read with the model every statement it has not read yet, and cache the readings.

    Returns what was planned and done: ``mode``, ``statements``, ``by_model`` (before),
    ``pending``, ``calls_planned``, and unless ``dry_run``: ``read``, ``failed`` (statements
    left to the rules), ``calls``, ``input_tokens``, ``output_tokens``, ``errors``."""
    from dakc.legal import index_for, invalidate

    settings = settings or Settings.of(kb.workspace)
    ix = index_for(kb)
    out: dict[str, Any] = {"mode": settings.mode, "configured": settings.configured, "provider": settings.provider,
                           "note": settings.note, "statements": len(ix.statements)}
    if settings.mode != "llm":
        return {**out, "by_model": 0, "pending": 0, "calls_planned": 0}
    todo = pending(ix)
    groups = batches(ix, todo, settings.batch)
    if settings.max_calls:
        groups = groups[:settings.max_calls]
    out.update(by_model=len(ix.statements) - len(todo), pending=len(todo), calls_planned=len(groups),
               model=model_of(ix.readings_fp))
    if dry_run or not groups:
        return out
    state_dir = kb.workspace.state_dir
    client = settings.client()
    cache = Cache(state_dir)
    done = failed = calls = tin = tout = 0
    errors: list[str] = []
    total = sum(len(g) for g in groups)
    _set_status(state_dir, running=True, total=total, done=0, failed=0, calls=0, error="")
    last_flush = time.monotonic()
    try:
        with ThreadPoolExecutor(max_workers=settings.jobs) as pool:
            futures = {pool.submit(_call, client, ix, g): g for g in groups}
            for fut in as_completed(futures):
                g = futures[fut]
                try:
                    rows, a, b, c = fut.result()
                except Exception as exc:  # noqa: BLE001 - a failed call leaves its statements to the rules
                    failed += len(g)
                    if len(errors) < 5:
                        errors.append(str(exc)[:300])
                    continue
                cache.put(ix.readings_fp, rows)
                done, failed = done + len(rows), failed + len(g) - len(rows)
                calls, tin, tout = calls + c, tin + a, tout + b
                _set_status(state_dir, done=done, failed=failed, calls=calls)
                if progress:
                    progress(done + failed, total)
                if time.monotonic() - last_flush > 120:  # let the desk show what is read so far
                    invalidate(kb)
                    last_flush = time.monotonic()
    finally:
        cache.close()
        _set_status(state_dir, running=False, error=errors[0] if errors else "")
        invalidate(kb)
    return {**out, "read": done, "failed": failed, "calls": calls, "input_tokens": tin, "output_tokens": tout,
            "errors": errors}


def read_in_background(workspace_root: Path) -> None:
    """The hearing desk's start-up pass: build the index, then read what the model has not."""
    from dakc.kb import KnowledgeBase

    kb = KnowledgeBase.open(workspace_root)
    try:
        settings = Settings.of(kb.workspace)
        if settings.mode != "llm":
            return
        plan = read(kb, settings, dry_run=True)
        if not plan["calls_planned"]:
            return
        log.warning("hearing desk: reading %d statements with %s (%d model calls); until then they are read by wording",
                    plan["pending"], settings.provider, plan["calls_planned"])
        res = read(kb, settings)
        log.warning("hearing desk: %d statements read by the model, %d left to the wording rules (%d calls)",
                    res.get("read", 0), res.get("failed", 0), res.get("calls", 0))
    except Exception as exc:  # noqa: BLE001 - the desk keeps the rule readings
        _set_status(kb.workspace.state_dir, running=False, error=str(exc)[:300])
        log.warning("hearing desk: model readings failed, using the wording rules: %s", exc)
    finally:
        kb.close()
