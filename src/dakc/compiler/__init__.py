"""The incremental compiler.

One build = scan -> compute (layer by layer, provider calls concurrent within
a layer) -> commit (one transaction) -> project. The compute phase never writes
knowledge to the store; it produces a :class:`ChangeSet`.

Strategies (see docs/benchmark.md):

``dakc``  passage-level verifying traces, content-addressed claims, signature
          checks and early cutoff at every layer.
``file``  a changed source is wholly dirty: all of its passages are
          re-extracted without cache and every page/summary reachable from its
          old or new claims is regenerated. Renames are delete + add. This
          emulates the file-level strategy of existing LLM-wiki tools.
``full``  discard derived state and cache, recompute everything (reference).
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple, TypeVar

from dakc.artifacts import (
    INDEX_ID,
    ClaimArt,
    EntityArt,
    IndexArt,
    PageArt,
    PassageArt,
    RelationshipArt,
    SummaryArt,
    Usage,
)
from dakc.errors import SourceError
from dakc.conflicts import Occurrence, ScopeRule
from dakc.conflicts import fingerprint as conflicts_fingerprint
from dakc.conflicts import index_rows, judge, rule_status, status_rules
from dakc.conflicts import verifier as cverify
from dakc.conflicts.verifier import Settings as VerifierSettings
from dakc import links as dlinks
from dakc import labels as dlabels
from dakc.claims import ExtractedClaim, match_revisions, plan_reuse, segment, sentence_key, split_sentences
from dakc.hashing import claim_id, entity_key, h, h_obj, normalize_claim, normalize_text, slugify
from dakc.ingestion import FileInfo, ScanResult, SourceRecord, new_source_id
from dakc.parsing import OCRError, ParseError, ParseOptions, parse_bytes
from dakc.providers import ClaimView, PageLead, ProviderBundle
from dakc.providers.deterministic import HeuristicExtractor
from dakc.provenance.trace import ground_body
from dakc.sources import SourceSet
from dakc.storage import KBState, Store
from dakc.transactions import ChangeSet, FaultInjector, commit
from dakc.transactions.lock import workspace_lock
from dakc import versions

STRATEGIES = ("dakc", "file", "full")
OPEN_KINDS = ("conflict", "possible")  # findings that ask for an edit (scoped ones do not)
RELATED_LIMIT = 10
T = TypeVar("T")
R = TypeVar("R")


class SourceChangedDuringBuild(RuntimeError):
    pass


# Hierarchical topic summaries (versions.SUMMARY). A topic with more than SECTION_FLAT
# pages is summarized in sections of about SECTION_FANIN pages, then from the section
# overviews (recursively, so no prompt grows without bound).
SECTION_FANIN = 32
SECTION_MAX = 4 * SECTION_FANIN
SECTION_FLAT = 2 * SECTION_FANIN
PAGE_FLAT = 2 * SECTION_FANIN  # entity pages with more claims are written in sections (versions.PAGE)
_CITE = re.compile(r"\[\^C(\d+)\]")


class SumItem(NamedTuple):
    key: str  # stable sort/boundary key: a page id, or the first page id of a section
    title: str
    lead: str
    count: int  # pages it stands for


def content_sections(items: list[T], key: Callable[[T], str], fanin: int = SECTION_FANIN) -> list[list[T]]:
    """Split ``items`` (sorted by ``key``) into sections whose boundaries depend only on
    the keys: a section ends after an item whose key hashes to 0 modulo ``fanin`` (or
    at 4 x ``fanin`` items). The split is a pure function of the set of keys, so an
    incremental build and a full rebuild agree, and adding or removing an item changes
    only the section that contains it (content-defined chunking, as in rsync or
    prolly trees)."""
    out: list[list[T]] = []
    cur: list[T] = []
    for it in items:
        cur.append(it)
        if int(h(key(it))[:8], 16) % fanin == 0 or len(cur) >= 4 * fanin:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def _section_label(first: int, last: int, citations: list[list[str]]) -> str:
    """A hub-page section's heading: its page-wide fact numbers and the documents it draws on.
    Built from the citations alone, so it changes with them and only causes a re-render."""
    counts = Counter(p for paths in citations for p in paths)
    top = [p for p, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    srcs = ", ".join(top[:2]) + (f" and {len(top) - 2} more" if len(top) > 2 else "")
    return f"Facts {first}–{last}" + (f", from {srcs}" if srcs else "")


def _renumber(text: str, offset: int, n: int) -> str:
    """Section-local citations [^C1..Cn] -> page-wide numbers; section headings one level down."""
    text = _CITE.sub(lambda m: f"[^C{offset + int(m.group(1))}]" if 1 <= int(m.group(1)) <= n else m.group(0), text)
    return re.sub(r"(?m)^(#{2,5}) ", lambda m: "#" + m.group(1) + " ", text)


def _hub_lead(name: str, mentions: list[tuple[str, ...]]) -> str:
    """A hub page's lead, written without an LLM (the same sentence the template writer uses)."""
    co = Counter(m for ms in mentions for m in ms if m.casefold() != name.casefold())
    about = f", most often alongside {sorted(co.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]}" if co else ""
    n = len(mentions)
    return f"{name} has {n} documented fact{'s' if n != 1 else ''}{about}. They are listed below in sections."


def _history_only_body(name: str) -> str:
    """The body of a page whose every claim is history: deterministic, no writer call."""
    return f"No current source describes {name}. What earlier sources recorded is listed under History."


def config_fingerprint(aliases: dict[str, str], provenance: str, conflict_rules: list[ScopeRule] | None = None) -> str:
    """Hash of the configuration that changes derived content. A change re-resolves entities
    and re-checks every page; only pages whose signatures changed are rebuilt.

    The status ``[[conflicts.scope]]`` rules declare is part of it, because it decides which
    claims a page shows under History. It is added only when some rule has a status, so a
    workspace without such rules keeps the fingerprint it had before History existed."""
    cfg: dict[str, Any] = {"aliases": aliases, "entity_resolution": versions.ENTITY_RESOLUTION, "provenance": provenance}
    declared = status_rules(conflict_rules)
    if declared:
        cfg["scope_status"] = declared
    return h_obj(cfg)


_config_fingerprint = config_fingerprint  # Compiler's keyword argument of the same name shadows it


def topic_of(path: str) -> str:
    return path.split("/", 1)[0] if "/" in path else "_root"


def page_id_for(entity_id: str) -> str:
    return "page:" + entity_id.split(":", 1)[1]


def summary_id_for(topic: str) -> str:
    return "sum:" + slugify(topic)


_FOOTNOTE = re.compile(r"\s*\[\^[^\]]+\]")


def first_paragraph(body: str) -> str:
    """The page *lead*: first non-heading paragraph, without citation markers."""
    for para in body.strip().split("\n\n"):
        para = para.strip()
        if para and not para.startswith("#"):
            return _FOOTNOTE.sub("", para).strip()
    return ""


@dataclass
class BuildReport:
    strategy: str
    dry_run: bool
    exact: bool = True
    build_id: int | None = None
    status: str = "planned"
    scan: dict[str, Any] = field(default_factory=dict)
    ops: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    counts: dict[str, int] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)
    planned_llm_calls: dict[str, int] = field(default_factory=dict)
    changes: dict[str, int] = field(default_factory=dict)
    revisions: list[tuple[str, str, float]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    duration_s: float = 0.0
    projection: dict[str, Any] = field(default_factory=dict)  # wiki file operations (compiler.projection.sync_projection)
    publications: list[dict[str, Any]] = field(default_factory=list)  # one PublishResult.to_dict() per publisher

    def op(self, category: str, ident: str) -> None:
        self.ops[category].append(ident)

    def n(self, category: str) -> int:
        return len(self.ops.get(category, []))

    def llm_calls(self) -> int:
        return self.usage.llm_calls + sum(self.planned_llm_calls.values())

    def has_work(self) -> bool:
        """True when the build changes anything. ``cutoff_*`` operations record
        artifacts that were checked and found unchanged, so they are not work."""
        return any(v for k, v in self.ops.items() if not k.startswith("cutoff_"))

    def to_dict(self, limit: int | None = None) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "dry_run": self.dry_run,
            "exact": self.exact,
            "build_id": self.build_id,
            "status": self.status,
            "has_work": self.has_work(),
            "scan": {k: (v[:limit] if limit and isinstance(v, list) else v) for k, v in self.scan.items()},
            "operations": {k: sorted(v)[:limit] for k, v in sorted(self.ops.items())},
            "operation_counts": {k: len(v) for k, v in sorted(self.ops.items())},
            "counts": self.counts,
            "usage": self.usage.as_dict(),
            "planned_llm_calls": self.planned_llm_calls,
            "changes": self.changes,
            "claim_revisions": [{"old": o, "new": n, "score": round(s, 1)} for o, n, s in self.revisions],
            "notes": self.notes,
            "duration_s": round(self.duration_s, 4),
            "projection": {k: (v[:limit] if limit and isinstance(v, list) else v) for k, v in self.projection.items()},
            "publications": self.publications,
        }


class Compiler:
    def __init__(
        self,
        store: Store,
        provider: ProviderBundle,
        source_root: Path | SourceSet,
        *,
        aliases: dict[str, str] | None = None,
        config_fingerprint: str = "",
        strategy: str = "dakc",
        jobs: int = 4,
        dry_run: bool = False,
        fault: FaultInjector | None = None,
        exclude: tuple[Path, ...] = (),
        sentence_reuse: bool = True,
        acquire_lock: bool = True,
        lock_timeout: float = 0.0,
        provenance: str = "report",
        conflict_rules: list[ScopeRule] | None = None,
        conflicts_accepted: set[str] | None = None,
        conflict_verifier: VerifierSettings | None = None,
        parse_options: ParseOptions | None = None,
        labeller: dlabels.RulesLabeller | dlabels.LLMLabeller | None = None,
    ):
        if strategy not in STRATEGIES:
            raise ValueError(f"strategy must be one of {STRATEGIES}")
        self.store = store
        self.provider = provider
        self.parse_options = parse_options or ParseOptions()
        self.versions = versions.current(self.parse_options.key())  # what this build records; the parser's includes OCR
        # A directory (the single-source case) or every configured source (RFC 0001).
        self.sources = source_root if isinstance(source_root, SourceSet) else SourceSet.from_root(source_root, exclude)
        self.alias_map = aliases or {}
        if provenance not in ("report", "strict"):
            raise ValueError("provenance must be 'report' or 'strict'")
        self.provenance = provenance
        self.conflict_rules = list(conflict_rules or [])
        self.config_fingerprint = config_fingerprint or _config_fingerprint(self.alias_map, provenance, self.conflict_rules)
        self._past: dict[str, bool] = {}  # source path -> declared past by a [[conflicts.scope]] rule
        self.strategy = strategy
        self.jobs = max(1, jobs)
        self.dry_run = dry_run
        self.fault = fault or FaultInjector()
        self.exclude = exclude
        self.forced = strategy in ("file", "full")
        self.sentence_reuse = sentence_reuse
        self.acquire_lock = acquire_lock
        self.lock_timeout = lock_timeout
        self.conflicts_fp = conflicts_fingerprint(self.conflict_rules, self.alias_map)
        self.conflicts_accepted = set(conflicts_accepted or ())  # reporting only: findings are stored either way
        self.verifier_settings = conflict_verifier  # None: the verifier is off (RFC 0002, phase 2)
        # [labels]: None when off. What a page shows of the labels (its sections) depends on the
        # labeller and the sections configured; a change re-checks every page.
        self.labeller = labeller
        self.labels_fp = h_obj([labeller.fingerprint, labeller.settings.sections]) if labeller is not None else ""

    # ================================================================== run
    def run(self) -> tuple[BuildReport, KBState | None]:
        """Compile. Holds the workspace build lock unless ``acquire_lock=False``
        (the caller already holds it) or this is a dry run (read-only)."""
        if self.dry_run or not self.acquire_lock:
            return self._run()
        with workspace_lock(self.store.path, self.lock_timeout):
            return self._run()

    def _run(self) -> tuple[BuildReport, KBState | None]:
        t0 = time.perf_counter()
        report = BuildReport(self.strategy, self.dry_run)
        if not self.dry_run:
            self.store.recover_aborted_builds()  # safe: we hold the build lock
        head_at_load = self.store.head
        old = self.store.load_state()
        result = self.sources.scan(old.sources, detect_renames=self.strategy != "file")
        report.scan = {
            **result.summary(),
            "new_paths": result.new,
            "modified_paths": [p for _, p in result.modified],
            "deleted_ids": result.deleted,
            "renamed_paths": [[o, n] for _, o, n in result.renamed],
            "duplicates": result.duplicates,
        }
        build_id = None if self.dry_run else self.store.begin_build(self.strategy, "dry-run" if self.dry_run else "compile")
        report.build_id = build_id
        try:
            cs, new_state = self._compute(old, result, report)
            report.changes = cs.counts()
            if self.provider.name == "claude-code":
                from dakc.providers.claude_code import LARGE_BUILD_CALLS

                if report.llm_calls() > LARGE_BUILD_CALLS:
                    report.notes.append(
                        f"{report.llm_calls():,} calls through Claude Code: subscription limits assume ordinary individual "
                        "use, and each call takes a few seconds. For a build this size, an API-key provider is better suited "
                        "(anthropic, openai, gemini, ...).")
            stats = {
                **report.to_dict(limit=200),
                "config_fingerprint": self.config_fingerprint,
                "provider": self.provider.name,
                "fingerprints": self.provider.fingerprints(),
                "compiler_versions": self.versions,
            }
            if self.dry_run:
                report.status = "planned"
            elif cs.empty and old.config_fingerprint == self.config_fingerprint and old.compiler_versions == self.versions:
                report.status = "noop"
                report.duration_s = time.perf_counter() - t0
                stats["duration_s"] = round(report.duration_s, 4)
                self.store.finish_build(build_id, "noop", stats)
            else:
                cs.meta["config_fingerprint"] = self.config_fingerprint
                cs.meta["compiler_versions"] = json.dumps(self.versions, sort_keys=True)
                report.duration_s = time.perf_counter() - t0
                stats["duration_s"] = round(report.duration_s, 4)
                commit(self.store, build_id, cs, old.versions, stats, self.fault, expected_head=head_at_load)
                report.status = "committed"
        except BaseException as exc:
            report.status = "failed"
            if build_id is not None:
                self.store.finish_build(build_id, "failed", {"strategy": self.strategy}, error=f"{type(exc).__name__}: {exc}")
            raise
        report.duration_s = time.perf_counter() - t0
        return report, (None if self.dry_run else new_state)

    # ============================================================== compute
    def _compute(self, old: KBState, sr: ScanResult, report: BuildReport) -> tuple[ChangeSet, KBState]:
        full = self.strategy == "full"
        # A store with history but no recorded versions predates versioning: treat every layer as outdated.
        has_history = bool(old.sources) or any(old.artifacts.values())
        stored_v = old.compiler_versions if old.compiler_versions or not has_history else {k: "unknown" for k in self.versions}
        # The parser version is PARSER, then the OCR setup ("parse/5 ocr=auto:tesseract-5.5.2:eng:300"). A new
        # PARSER re-reads every source; a new OCR setup alone (Tesseract installed or upgraded, [parsing] edited)
        # re-reads only PDFs.
        stored_base, _, stored_ocr = str(stored_v.get("parser") or "").partition(" ")
        current_base, _, current_ocr = self.versions["parser"].partition(" ")
        parser_changed = has_history and not full and stored_base != current_base
        ocr_changed = has_history and not full and not parser_changed and stored_ocr != current_ocr
        if ocr_changed:
            report.notes.append(f"OCR setup changed since HEAD ({stored_ocr or 'none'} -> {current_ocr}): PDF sources read again")
        identity_changed = has_history and not full and stored_v.get("claim_identity") != versions.CLAIM_IDENTITY
        render_changed = has_history and not full and stored_v.get("render") != versions.RENDER
        summary_changed = has_history and not full and stored_v.get("summary") != versions.SUMMARY
        page_changed = has_history and not full and stored_v.get("page") != versions.PAGE
        for layer, key, changed in (("parser", "parser", parser_changed), ("claim identity", "claim_identity", identity_changed),
                                    ("rendering", "render", render_changed), ("summary structure", "summary", summary_changed),
                                    ("page structure", "page", page_changed)):
            if changed:
                report.notes.append(f"{layer} logic changed since HEAD ({stored_v.get(key)} -> current): affected layer recomputed")
        P = self.provider
        checker = getattr(P, "checker", None)
        # What a passage's claims come from: the extractor, and the claim check when it is on.
        extracted_by = P.extractor.fingerprint + (f"+{checker.fingerprint}" if checker is not None else "")
        base_passages: dict[str, PassageArt] = {} if full else dict(old.of("passage"))  # type: ignore[arg-type]
        base_claims: dict[str, ClaimArt] = {} if full else dict(old.of("claim"))  # type: ignore[arg-type]
        passages = dict(base_passages)
        claims = dict(base_claims)
        entities: dict[str, EntityArt] = {} if full else dict(old.of("entity"))  # type: ignore[arg-type]
        rels: dict[str, RelationshipArt] = {} if full else dict(old.of("relationship"))  # type: ignore[arg-type]
        pages: dict[str, PageArt] = {} if full else dict(old.of("page"))  # type: ignore[arg-type]
        summaries: dict[str, SummaryArt] = {} if full else dict(old.of("summary"))  # type: ignore[arg-type]

        passages_by_source: dict[str, set[str]] = defaultdict(set)
        for p in passages.values():
            passages_by_source[p.source_id].add(p.id)
        claims_by_passage: dict[str, set[str]] = defaultdict(set)
        for c in claims.values():
            for pid in c.passage_ids:
                claims_by_passage[pid].add(c.id)

        # ------------------------------------------------------------ sources
        sources: dict[str, SourceRecord] = dict(old.sources)
        taken = self.store.all_source_ids()
        to_parse: list[tuple[str, FileInfo]] = []
        removed_pids: set[str] = set()
        renamed_sources: set[str] = set()

        for sid in sr.deleted:
            sources.pop(sid, None)
            removed_pids |= passages_by_source.get(sid, set())
            report.op("source_deleted", sid)
        for sid, _old_path, new_path in sr.renamed:
            sources[sid] = replace(old.sources[sid], path=new_path)
            renamed_sources.add(sid)
            report.op("source_renamed", sid)
            if full:
                to_parse.append((sid, sr.files[new_path]))
        for sid, path in sr.revised:  # a new revision with the same bytes: only the registry learns it
            if sid in sources:
                sources[sid] = replace(sources[sid], revision=sr.files[path].revision)
                report.op("source_revised", sid)
        for sid, path in sr.modified:
            to_parse.append((sid, sr.files[path]))
            report.op("source_modified", sid)
        for path in sr.new:
            sid = new_source_id(path, taken)
            to_parse.append((sid, sr.files[path]))
            report.op("source_new", sid)
        if full or parser_changed:
            for sid in sr.unchanged:
                to_parse.append((sid, sr.files[old.sources[sid].path]))
        elif ocr_changed:
            for sid in sr.unchanged:
                if sr.files[old.sources[sid].path].source_type == "pdf":
                    to_parse.append((sid, sr.files[old.sources[sid].path]))
        to_parse = list(dict(to_parse).items())  # a source that was moved and edited is parsed once

        added: dict[str, PassageArt] = {}
        doc_links: dict[str, dlinks.DocLinks] = {}  # the links and anchors of every document read in this build
        reheaded: set[str] = set()  # kept passages whose heading changed
        reannotated: set[str] = set()  # kept passages whose comment refs changed
        gone_by_source: dict[str, set[str]] = defaultdict(set)  # replaced passage versions, for sentence reuse
        for sid, info in sorted(to_parse, key=lambda t: t[1].path):
            try:
                raw = info.read()
            except SourceError:
                raise
            except Exception as exc:
                raise SourceError(f"{info.path} (source {info.origin!r}) could not be read: {type(exc).__name__}: {exc}") from exc
            if h(raw) != info.raw_hash:
                raise SourceChangedDuringBuild(f"{info.path} changed while compiling; run again")
            try:
                doc_links[sid] = dlinks.extract(raw, info.source_type)
            except Exception:  # a document whose links cannot be read still compiles
                doc_links[sid] = dlinks.DocLinks()
            try:
                doc = parse_bytes(raw, info.source_type, self.parse_options)
                new_passages = segment(sid, doc)
                text_hash = doc.text_hash
                report.notes.extend(f"{info.path}: {w}" for w in doc.warnings)
            except OCRError as exc:  # never store a document with pages missing: fail, commit nothing
                raise SourceError(f"{info.path}: {exc}") from exc
            except ParseError as exc:
                report.notes.append(f"parse error in {info.path}: {exc}")
                new_passages, text_hash = [], h(f"parse-error:{exc}")
            report.op("source_processed", sid)
            sources[sid] = SourceRecord(sid, info.path, info.raw_hash, text_hash, info.size, info.source_type, info.key, info.revision)
            old_pids = passages_by_source.get(sid, set())
            new_by_id = {p.id: p for p in new_passages}
            if self.strategy == "file":
                gone, fresh = set(old_pids), set(new_by_id)
            else:
                gone, fresh = old_pids - set(new_by_id), set(new_by_id) - old_pids
            removed_pids |= gone
            gone_by_source[sid] |= gone
            for pid in fresh:
                p = new_by_id[pid]
                added[pid] = PassageArt(pid, sid, p.text, p.text_hash, p.heading, p.occurrence, extracted_by, p.refs)
            # A passage's id covers its text, not its heading: a heading inserted or renamed
            # above it keeps the passage (and its claims) but moves it to another section.
            # Nor its comment refs: a comment edited, added or removed after a sentence
            # keeps the passage and its claims, and only the passage is rewritten. Nothing
            # downstream reads refs (trace reads them from the passage), so no claim, page
            # or summary changes, and no provider is called.
            for pid in sorted(old_pids & new_by_id.keys()):
                if passages[pid].heading != new_by_id[pid].heading:
                    passages[pid] = replace(passages[pid], heading=new_by_id[pid].heading)
                    reheaded.add(pid)
                    report.op("passage_heading_changed", pid)
                if passages[pid].refs != new_by_id[pid].refs:
                    passages[pid] = replace(passages[pid], refs=new_by_id[pid].refs)
                    reannotated.add(pid)
                    report.op("passage_refs_changed", pid)
        report.counts["sources_processed"] = len(to_parse)

        # Passages whose claims came from a different extractor (model, prompt or
        # algorithm changed) or claim check are stale even though their text is unchanged.
        # The extraction cache is keyed by the extractor alone: turning the check on or
        # off checks passages again without extracting them again.
        for pid in sorted(passages):
            p = passages[pid]
            # A parser change can split a kept passage into other sentences: its claims are
            # derived again from the extraction cache, whose evidence is sentence text, so
            # their sentence indices follow the new split (free unless a sentence changed).
            if pid not in removed_pids and pid not in added and (p.extracted_by != extracted_by or identity_changed
                                                                 or parser_changed):
                removed_pids.add(pid)
                added[pid] = replace(p, extracted_by=extracted_by)
                report.op("extractor_changed" if p.extracted_by != extracted_by
                          else "claim_identity_changed" if identity_changed else "parser_changed", pid)
        # An extractor or a claim check that reads the heading path was given the old
        # heading: its verdict may name the wrong speaker or subject, and a full build would
        # extract (or check) the passage again.
        if getattr(P.extractor, "reads_heading", False) or checker is not None:
            for pid in sorted(reheaded - removed_pids - added.keys()):
                removed_pids.add(pid)
                added[pid] = passages[pid]
                report.op("heading_changed_reextract", pid)

        # --------------------------------------------------------- extraction
        ex = P.extractor
        reads_heading = bool(getattr(ex, "reads_heading", False))

        def cache_key(p: PassageArt) -> str:
            if reads_heading:
                return h(f"{ex.fingerprint}\x00{p.text_hash}\x00{p.heading}")
            return h(f"{ex.fingerprint}\x00{p.text_hash}")

        reuse = self.sentence_reuse and not self.forced
        prior_keys_needed = {
            cache_key(base_passages[g]) for gs in gone_by_source.values() for g in gs if g in base_passages
        } if reuse else set()
        keys = {pid: cache_key(p) for pid, p in added.items()}
        cached = {} if self.forced else self.store.cache_get_many(set(keys.values()) | prior_keys_needed)

        def from_cache(entries: list, text: str) -> list[ExtractedClaim]:
            pos = {}
            for i, x in enumerate(split_sentences(text)):
                pos.setdefault(sentence_key(x), i)
            return [ExtractedClaim(e[0], tuple(e[1]), tuple(sorted(pos[k] for k in (e[2] if len(e) > 2 else []) if k in pos))) for e in entries]

        def resolves(entries: list, text: str) -> bool:
            """Every sentence a cached claim cites is still a sentence of the passage. Not
            after a parser change that split the passage another way: extracted again."""
            have = {sentence_key(x) for x in split_sentences(text)}
            return all(k in have for e in entries if len(e) > 2 for k in e[2])

        def to_cache(claims_: list[ExtractedClaim], text: str) -> list:
            skeys = [sentence_key(x) for x in split_sentences(text)]
            return [[c.text, list(c.mentions), [skeys[i] for i in c.evidence if 0 <= i < len(skeys)]] for c in claims_]

        results: dict[str, list[ExtractedClaim] | None] = {}
        to_call: list[tuple[PassageArt, tuple[int, ...] | None, list[ExtractedClaim]]] = []
        pending: list[tuple[str, list]] = []
        n_sentences_reused = n_sentences_extracted = 0
        for pid in sorted(added):
            p = added[pid]
            if keys[pid] in cached and not resolves(cached[keys[pid]], p.text):
                report.op("cached_sentences_changed", pid)
            elif keys[pid] in cached:
                report.usage.cache_hits += 1
                results[pid] = from_cache(cached[keys[pid]], p.text)
                report.op("extraction_cache_hit", pid)
                continue
            targets: tuple[int, ...] | None = None
            reused: list[ExtractedClaim] = []
            if reuse and gone_by_source.get(p.source_id):
                prior, prior_sentence_keys = [], set()
                for g in gone_by_source[p.source_id]:
                    gp = base_passages.get(g)
                    if gp is not None and reads_heading and gp.heading != p.heading:
                        continue  # extracted under another heading: its claims are not reused
                    entries = cached.get(cache_key(gp)) if gp else None
                    if entries is None:
                        continue  # no evidence for this version: its sentences count as new
                    prior += [(e[0], tuple(e[1]), tuple(e[2])) for e in entries if len(e) > 2]
                    prior_sentence_keys |= {sentence_key(x) for x in split_sentences(gp.text)}
                if prior_sentence_keys:
                    reused, dirty = plan_reuse(prior, prior_sentence_keys, p.text)
                    targets = tuple(dirty)
                    n_sentences_reused += len(split_sentences(p.text)) - len(dirty)
            if targets == ():
                results[pid] = reused
                report.op("sentence_reuse_only", pid)
                if not self.dry_run:
                    pending.append((keys[pid], to_cache(reused, p.text)))
            else:
                n_sentences_extracted += len(targets) if targets is not None else len(split_sentences(p.text))
                to_call.append((p, targets, reused))
                report.op("reextract", pid)
        report.counts["sentences_reused"] = n_sentences_reused
        report.counts["sentences_extracted"] = n_sentences_extracted

        if self.dry_run and not ex.free:
            # The facts in new or edited text are unknown until it is extracted. Estimate
            # them with the free heuristic extractor, so the plan also counts the pages and
            # summaries that new facts would touch (an estimate, not a bound).
            report.exact = False
            report.planned_llm_calls["extract"] = len(to_call)
            if to_call:
                report.notes.append("LLM provider: extraction calls are exact; the facts in new text are estimated with "
                                    "the heuristic extractor, so page and summary counts are an estimate")
            estimator = HeuristicExtractor()
            for p, targets, reused in to_call:
                seen = {claim_id(c.text) for c in reused}
                guess = [c for c in estimator.extract(p.text, targets).claims if claim_id(c.text) not in seen]
                results[p.id] = list(reused) + guess
        else:
            # Cache rows are content-addressed facts about provider output, not
            # knowledge: they are flushed even if the build later fails, so a
            # retry does not pay for the same extraction twice.
            try:
                for (p, targets, reused), res in self._map(lambda it: ex.extract(it[0].text, it[1], heading=it[0].heading) if reads_heading else ex.extract(it[0].text, it[1]), to_call, ex.is_llm, "extract"):
                    report.usage.add("extract", llm=ex.is_llm, input_tokens=res.input_tokens, output_tokens=res.output_tokens, calls=getattr(res, "calls", 1))
                    seen = {claim_id(c.text) for c in reused}
                    merged = list(reused) + [c for c in res.claims if claim_id(c.text) not in seen]
                    results[p.id] = merged
                    report.counts["claims_from_provider"] = report.counts.get("claims_from_provider", 0) + len(res.claims)
                    if not self.dry_run:
                        pending.append((keys[p.id], to_cache(merged, p.text)))
                        if len(pending) >= 512:
                            self.store.cache_put_many(pending, ex.fingerprint)
                            pending.clear()
            finally:
                if pending and not self.dry_run:
                    self.store.cache_put_many(pending, ex.fingerprint)
        if checker is not None:
            if self.dry_run:
                report.notes.append("the claim check runs when the passages are built; claim counts are before it")
            else:
                self._check_claims(checker, added, results, report)
        report.counts["claims_extracted"] = sum(len(v) for v in results.values() if v)
        report.counts.setdefault("claims_from_provider", 0)

        # ------------------------------------------------------------- claims
        touched_claims: set[str] = set()
        for pid in sorted(removed_pids):
            for cid in sorted(claims_by_passage.get(pid, ())):
                c = claims.get(cid)
                if c is None:
                    continue
                claims[cid] = ClaimArt(cid, tuple(s for s in c.supports if s[0] != pid))
                touched_claims.add(cid)
            passages.pop(pid, None)
            claims_by_passage.pop(pid, None)
        for pid in sorted(added):
            passages[pid] = added[pid]
            for ec in results.get(pid) or ():
                cid = claim_id(ec.text)
                prev = claims.get(cid)
                supports = {s[0]: s for s in prev.supports} if prev else {}
                supports[pid] = (pid, normalize_text(ec.text), tuple(sorted(set(ec.mentions))), tuple(sorted(set(ec.evidence))))
                claims[cid] = ClaimArt(cid, tuple(sorted(supports.values())))
                claims_by_passage[pid].add(cid)
                touched_claims.add(cid)
        for cid in sorted(touched_claims):
            if not claims[cid].supports:
                del claims[cid]
                if cid in base_claims:
                    report.op("retract_claim", cid)
            elif cid not in base_claims:
                report.op("new_claim", cid)
            elif claims[cid].state_hash != base_claims[cid].state_hash:
                report.op("claim_provenance_changed" if claims[cid].content_hash == base_claims[cid].content_hash else "claim_changed", cid)
            else:
                report.op("claim_reproduced", cid)
        retracted = {c: base_claims[c].text for c in report.ops.get("retract_claim", [])}
        created = {c: claims[c].text for c in report.ops.get("new_claim", [])}
        if retracted and created and len(retracted) * len(created) <= 40_000:
            report.revisions = [(retracted[o], created[n], s) for o, n, s in match_revisions(retracted, created)]

        # -------------------------------------------- entities & relationships
        config_changed = bool(old.config_fingerprint) and old.config_fingerprint != self.config_fingerprint and not full
        if config_changed:
            report.notes.append("configuration changed (aliases, entity resolution, provenance mode or the status of "
                                "[[conflicts.scope]] rules): entities re-resolved and pages re-checked")
        members: dict[str, set[str]] = {}
        rel_members: dict[str, set[str]] = {}
        touched_entities: set[str] = set()
        touched_rels: set[str] = set()

        def ent_members(eid: str) -> set[str]:
            if eid not in members:
                members[eid] = set(entities[eid].claim_ids) if eid in entities else set()
            return members[eid]

        def rel_set(rid: str) -> set[str]:
            if rid not in rel_members:
                rel_members[rid] = set(rels[rid].claim_ids) if rid in rels else set()
            return rel_members[rid]

        if config_changed:
            touched_entities |= set(entities)
            touched_rels |= set(rels)
            members = {e: set() for e in entities}
            rel_members = {r: set() for r in rels}
            assignments = [(None, c) for c in claims.values()]
        else:
            assignments = [(base_claims.get(cid), claims.get(cid)) for cid in sorted(touched_claims)]
        for before, after in assignments:
            old_e = self._entity_ids(before) if before is not None else set()
            new_e = self._entity_ids(after) if after is not None else set()
            cid = (after or before).id  # type: ignore[union-attr]
            for e in old_e - new_e:
                ent_members(e).discard(cid)
            for e in new_e - old_e:
                ent_members(e).add(cid)
            touched_entities |= old_e | new_e
            old_r, new_r = self._pairs(old_e), self._pairs(new_e)
            for r in old_r - new_r:
                rel_set(r).discard(cid)
            for r in new_r - old_r:
                rel_set(r).add(cid)
            touched_rels |= old_r | new_r

        rels_by_entity: dict[str, set[str]] = defaultdict(set)
        for r in rels.values():
            rels_by_entity[r.a].add(r.id)
            rels_by_entity[r.b].add(r.id)
        for rid in sorted(touched_rels):
            cids = rel_set(rid)
            a, b = self._rel_endpoints(rid)
            if cids:
                rels[rid] = RelationshipArt(rid, a, b, tuple(sorted(cids)))
                rels_by_entity[a].add(rid)
                rels_by_entity[b].add(rid)
            else:
                rels.pop(rid, None)
                rels_by_entity[a].discard(rid)
                rels_by_entity[b].discard(rid)

        name_changed: set[str] = set()
        for eid in sorted(touched_entities):
            cids = ent_members(eid)
            if not cids:
                if entities.pop(eid, None) is not None:
                    report.op("delete_entity", eid)
                continue
            name = self._display_name(eid, cids, claims)
            prev = entities.get(eid)
            entities[eid] = EntityArt(eid, name, tuple(sorted(cids)))
            if prev is None or prev.name != name:
                name_changed.add(eid)
            if prev is None or prev.state_hash != entities[eid].state_hash:
                report.op("reconcile_entity", eid)

        # -------------------------------------------------------------- pages
        candidates: set[str] = set(touched_entities)
        for rid in touched_rels:
            candidates |= set(self._rel_endpoints(rid))
        for eid in name_changed:
            for rid in rels_by_entity.get(eid, ()):
                if rid in rels:
                    candidates |= {rels[rid].a, rels[rid].b}
        if renamed_sources:
            moved = {pid for sid in renamed_sources for pid in passages_by_source.get(sid, ())}
            for pid in moved:
                for cid in claims_by_passage.get(pid, ()):
                    if cid in claims:
                        candidates |= self._entity_ids(claims[cid])
        if full or render_changed or page_changed:
            candidates |= set(entities)
        # Pages written by a different writer (model, prompt) are stale even if no source changed.
        drifted = {p.entity_id for p in pages.values() if p.generator != P.writer.fingerprint}
        if drifted:
            report.notes.append(f"{len(drifted)} page(s) were written by a different page writer: regenerated")
            candidates |= drifted
        # Labels ([labels]): claims labelled in this build re-render the pages that list them; a
        # changed labeller or set of sections re-checks every page.
        label_of, freshly_labelled = self._labels(report, claims)
        labels_meta_changed = (self.store.get_meta("labels_fp") or "") != self.labels_fp
        if labels_meta_changed and has_history:
            candidates |= set(entities)
        for cid in freshly_labelled:
            if cid in claims:
                candidates |= self._entity_ids(claims[cid])

        W = P.writer
        # Pages with up to PAGE_FLAT claims are written in one call (unchanged since v0.1).
        # A hub page is written in sections: its claims, in the same order as a small page's
        # (claim text, then id), are split with content_sections; each section is written with
        # its own citation numbers and cached by a signature over its claims. Membership
        # depends on the claims alone, so moved citations or headings never rewrite a section.
        # Page-wide numbers and section labels are assigned when the page is assembled, so an
        # insertion renumbers citations without rewriting any text.
        #
        # History (versions.RENDER = render/2): a claim whose every support lies in a document
        # a [[conflicts.scope]] rule declares past is not given to the writer. It is listed,
        # deterministically, in the page's History section. The split is part of both
        # signatures: the generation signature covers the current claims only, and the render
        # signature the history list, so a claim that moves between the two rebuilds exactly
        # the pages that show it. A page with no history claims is built exactly as before.
        page_plans: list[tuple[str, EntityArt, list[str], list[str], str, list[tuple[str, list[str]]] | None]] = []
        regen: list[tuple[Any, str, tuple[ClaimView, ...]]] = []
        for eid in sorted(candidates):
            pid = page_id_for(eid)
            ent = entities.get(eid)
            if ent is None:
                if pid in pages:
                    del pages[pid]
                    report.op("delete_page", pid)
                continue
            prev = pages.get(pid)
            order = sorted(ent.claim_ids, key=lambda c: (normalize_claim(claims[c].text), c))
            history = self._history(order, claims, passages, sources)
            if history:
                in_history = set(history)
                current = [c for c in order if c not in in_history]
            else:
                current = order
            if len(current) <= PAGE_FLAT:
                gen_sig = h_obj([W.fingerprint, ent.name, [(c, claims[c].content_hash) for c in current]])
                page_plans.append((pid, ent, current, history, gen_sig, None))
                if current and (self.forced or prev is None or prev.gen_sig != gen_sig):
                    views = tuple(ClaimView(f"C{i + 1}", claims[c].text, claims[c].mentions) for i, c in enumerate(current))
                    regen.append((pid, ent.name, views))
                    report.op("regenerate_page", pid)
                continue
            cached = {sec[0] for sec in prev.sections} if prev is not None else set()
            secs: list[tuple[str, list[str]]] = []
            rewritten = False
            for chunk in content_sections(current, key=lambda c: c):
                sig_s = h_obj([W.fingerprint, versions.PAGE, ent.name, [(c, claims[c].content_hash) for c in chunk]])
                secs.append((sig_s, chunk))
                if self.forced or sig_s not in cached:
                    views = tuple(ClaimView(f"C{j + 1}", claims[c].text, claims[c].mentions) for j, c in enumerate(chunk))
                    regen.append(((pid, len(secs) - 1), ent.name, views))
                    report.op("regenerate_section", f"{pid}#{len(secs)}")
                    rewritten = True
                else:
                    report.op("cutoff_section", f"{pid}#{len(secs)}")
            gen_sig = h_obj([W.fingerprint, versions.PAGE, ent.name, [sec[0] for sec in secs]])
            page_plans.append((pid, ent, current, history, gen_sig, secs))
            if rewritten:
                report.op("regenerate_page", pid)

        bodies: dict[Any, tuple[str, str]] = {}
        if self.dry_run and not W.free:
            report.exact = False
            report.planned_llm_calls["page"] = len(regen)
            for key, _, _ in regen:
                bodies[key] = ("(pending regeneration)", f"(pending {key})")
        else:
            for item, res in self._map(lambda it: W.write(it[1], it[2]), regen, W.is_llm, "page"):
                report.usage.add("page", llm=W.is_llm, input_tokens=res.input_tokens, output_tokens=res.output_tokens)
                bodies[item[0]] = (res.text, first_paragraph(res.text))

        changed_pages: set[str] = set(report.ops.get("delete_page", []))
        for pid, ent, current, history, gen_sig, secs in page_plans:
            prev = pages.get(pid)
            shown = current + history  # citation order: [^C1..Cn] the current claims, then History
            citations = [sorted({sources[passages[p].source_id].path for p in claims[c].passage_ids}) for c in shown]
            stored: tuple[tuple[str, str, str, tuple[str, ...]], ...] = ()
            if secs is None:
                if current:
                    body = bodies[pid][0] if pid in bodies else prev.body  # type: ignore[union-attr]
                else:
                    body = _history_only_body(ent.name)
                written = pid in bodies
            else:
                old_text = {sec[0]: sec[2] for sec in prev.sections} if prev is not None else {}
                parts, offset, kept = [], 0, []
                for i, (sig_s, chunk) in enumerate(secs):
                    local = bodies[(pid, i)][0] if (pid, i) in bodies else old_text[sig_s]
                    label = _section_label(offset + 1, offset + len(chunk), citations[offset:offset + len(chunk)])
                    kept.append((sig_s, label, local, tuple(chunk)))
                    parts.append(f"## {label}\n\n" + _renumber(local, offset, len(chunk)))
                    offset += len(chunk)
                stored = tuple(kept)
                body = _hub_lead(ent.name, [claims[c].mentions for c in current]) + "\n\n" + "\n\n".join(parts)
                written = any((pid, i) in bodies for i in range(len(secs)))
            dropped: list[str] = []
            display = body
            if self.provenance == "strict":
                display, dropped = ground_body(body, len(current))
            lead = first_paragraph(display)
            related = self._related(ent.id, rels_by_entity, rels, entities)
            topic_votes: Counter[str] = Counter(topic_of(p) for paths in citations for p in paths)
            topic = sorted(topic_votes.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            history_texts = [claims[c].text for c in history]
            sections = self._label_sections(current, claims, label_of)
            render_sig = h_obj([gen_sig, versions.RENDER, self.provenance, related, citations,
                                list(zip(history, history_texts))] + ([sections] if sections else []))
            rendered = self._render_page(ent.name, display, related, citations, history_texts, sections)
            page = PageArt(
                pid, ent.id, ent.name, body, lead, rendered, tuple(shown),
                tuple(sorted(set(rels_by_entity.get(ent.id, ())) & rels.keys())), topic, gen_sig, render_sig, W.fingerprint,
                tuple(dropped), stored, tuple(history),
            )
            if prev is None or prev.state_hash != page.state_hash:
                changed_pages.add(pid)
                if not written:
                    report.op("rerender_page", pid)
            elif not written:
                report.op("cutoff_page", pid)
            pages[pid] = page

        # ---------------------------------------------------------- summaries
        # Up to SECTION_FLAT pages: one call over the page leads (unchanged since v0.1).
        # Larger topics: content-defined sections, each summarized from its leads and
        # cached by a signature over them; the topic is summarized from the section
        # overviews. An edit regenerates the sections it touched and the levels above.
        S = P.summarizer
        old_pages = old.of("page")
        topics: set[str] = set()
        for pid in changed_pages:
            if pid in old_pages:
                topics.add(old_pages[pid].topic)  # type: ignore[attr-defined]
            if pid in pages:
                topics.add(pages[pid].topic)
        if full or render_changed or summary_changed:
            topics |= {p.topic for p in pages.values()}
        topics |= {sm.topic for sm in summaries.values() if sm.generator != S.fingerprint}  # summarizer drift
        pages_by_topic: dict[str, list[PageArt]] = defaultdict(list)
        if topics:
            for p in pages.values():
                if p.topic in topics:
                    pages_by_topic[p.topic].append(p)
        pending = self.dry_run and not S.free  # plan LLM calls without making them
        section_cache: dict[str, str] = {}
        for sm in summaries.values():
            for sig_s, _title, body_s in sm.sections:  # type: ignore[attr-defined]
                section_cache[sig_s] = body_s

        def summarize_all(items: list[tuple[Any, str, tuple[PageLead, ...]]]) -> dict[Any, str]:
            if pending:
                if items:
                    report.exact = False
                    report.planned_llm_calls["summary"] = report.planned_llm_calls.get("summary", 0) + len(items)
                return {it[0]: "(pending regeneration)" for it in items}
            out: dict[Any, str] = {}
            for item, res in self._map(lambda it: S.summarize(it[1], it[2]), items, S.is_llm, "summary"):
                report.usage.add("summary", llm=S.is_llm, input_tokens=res.input_tokens, output_tokens=res.output_tokens)
                out[item[0]] = res.text
            return out

        plans: dict[str, dict[str, Any]] = {}
        tree: dict[str, list[SumItem]] = {}  # hierarchical topics: the items of the level being built
        for topic in sorted(topics):
            sid = summary_id_for(topic)
            members_ = sorted(pages_by_topic.get(topic, []), key=lambda p: (p.title.casefold(), p.id))
            if not members_:
                if summaries.pop(sid, None) is not None:
                    report.op("delete_summary", sid)
                continue
            plans[sid] = {"topic": topic, "members": members_, "sections": []}
            if len(members_) > SECTION_FLAT:
                tree[sid] = [SumItem(p.id, p.title, p.lead, 1) for p in sorted(members_, key=lambda p: p.id)]

        level = 1
        while any(len(items) > SECTION_FLAT for items in tree.values()):
            todo: list[tuple[Any, str, tuple[PageLead, ...]]] = []
            built: dict[str, list[tuple[list[SumItem], str, int, str]]] = {}
            for sid, items in tree.items():
                if len(items) <= SECTION_FLAT:
                    continue
                topic = plans[sid]["topic"]
                entries = built.setdefault(sid, [])
                for chunk in content_sections(items, key=lambda it: it.key):
                    title = chunk[0].title if len(chunk) == 1 else f"{chunk[0].title} – {chunk[-1].title}"
                    count = sum(it.count for it in chunk)
                    sig_s = h_obj([S.fingerprint, versions.SUMMARY, topic, level,
                                   [(it.key, it.title, h(it.lead), it.count) for it in chunk]])
                    entries.append((chunk, title, count, sig_s))
                    op = f"{sid}#{level}:{chunk[0].key}"
                    if self.forced or sig_s not in section_cache:
                        leads = tuple(PageLead(it.title, it.key.split(":", 1)[-1] if level == 1 else "", it.lead, it.count) for it in chunk)
                        todo.append(((sid, len(entries) - 1), f"{topic} ({title})", leads))
                        report.op("regenerate_section", op)
                    else:
                        report.op("cutoff_section", op)
            bodies = summarize_all(todo)
            for sid, entries in built.items():
                next_items = []
                for i, (chunk, title, count, sig_s) in enumerate(entries):
                    body_s = bodies[(sid, i)] if (sid, i) in bodies else section_cache[sig_s]
                    label = f"{title} ({count} page{'s' if count != 1 else ''})"
                    plans[sid]["sections"].append((sig_s, label, body_s, level, [it.key for it in chunk]))
                    next_items.append(SumItem(chunk[0].key, label, body_s, count))
                tree[sid] = next_items
            level += 1

        sum_regen: list[tuple[Any, str, tuple[PageLead, ...]]] = []
        for sid, plan in plans.items():
            topic, members_ = plan["topic"], plan["members"]
            if sid in tree:
                items = tree[sid]
                sig = h_obj([S.fingerprint, versions.SUMMARY, topic, "top", [(it.key, it.title, h(it.lead), it.count) for it in items]])
                leads = tuple(PageLead(it.title, "", it.lead, it.count) for it in items)
            else:
                sig = h_obj([S.fingerprint, topic, [(p.id, p.title, h(p.lead)) for p in members_]])
                leads = tuple(PageLead(p.title, p.id.split(":", 1)[1], p.lead) for p in members_)
            plan["sig"] = sig
            prev_s = summaries.get(sid)
            if self.forced or prev_s is None or prev_s.sig != sig or not prev_s.body:
                sum_regen.append((sid, topic, leads))
                report.op("regenerate_summary", sid)
        # Like pages, every summary gets exactly one of regenerate / re-render / cutoff.
        sum_bodies = summarize_all(sum_regen)
        for sid, plan in plans.items():
            topic, members_, sig, secs = plan["topic"], plan["members"], plan["sig"], plan["sections"]
            prev_s = summaries.get(sid)
            body = sum_bodies.get(sid)
            if body is None:
                body = prev_s.body  # generation signature unchanged: reuse the generated text
            if secs:
                by_id = {p.id: p for p in members_}
                blocks = [f"### {label}\n\n{body_s}\n\n" + "\n".join(
                    f"- [{by_id[k].title}](../pages/{k.split(':', 1)[1]}.md)" for k in keys)
                    for _sig, label, body_s, lvl, keys in secs if lvl == 1]
                listing = "## Sections\n\n" + "\n\n".join(blocks)
                render_sig = h_obj([sig, versions.RENDER, listing, [x[0] for x in secs]])
            else:
                links = "\n".join(f"- [{p.title}](../pages/{p.id.split(':', 1)[1]}.md)" for p in members_)
                listing = f"## Pages\n\n{links}"
                render_sig = h_obj([sig, versions.RENDER, links])
            if sid not in sum_bodies and prev_s is not None and prev_s.render_sig == render_sig:
                report.op("cutoff_summary", sid)
                continue  # nothing to do: keep the previous version
            rendered = f"# Topic: {topic}\n\n{body}\n\n{listing}\n"
            if sid not in sum_bodies:
                report.op("rerender_summary", sid)
            summaries[sid] = SummaryArt(sid, topic, f"Topic: {topic}", rendered, tuple(p.id for p in members_), sig,
                                        S.fingerprint, body, render_sig, tuple((x[0], x[1], x[2]) for x in secs))

        # -------------------------------------------------------------- index
        page_entries = sorted(((p.title, p.id) for p in pages.values()), key=lambda t: (t[0].casefold(), t[1]))
        sum_entries = sorted(((s.title, s.id) for s in summaries.values()), key=lambda t: (t[0].casefold(), t[1]))
        index_sig = h_obj([versions.RENDER, page_entries, sum_entries])
        old_index = old.of("index").get(INDEX_ID)
        index: IndexArt | None = None
        if page_entries or sum_entries:
            if old_index is not None and not full and old_index.sig == index_sig:  # type: ignore[attr-defined]
                index = old_index  # type: ignore[assignment]
                report.op("cutoff_index", INDEX_ID)
            else:
                lines = ["# Index", "", "## Topics", ""]
                lines += [f"- [{t}](summaries/{i.split(':', 1)[1]}.md)" for t, i in sum_entries]
                lines += ["", "## Pages", ""]
                lines += [f"- [{t}](pages/{i.split(':', 1)[1]}.md)" for t, i in page_entries]
                index = IndexArt(INDEX_ID, "\n".join(lines) + "\n", tuple(i for _, i in page_entries), tuple(i for _, i in sum_entries), index_sig)
                report.op("rerender_index", INDEX_ID)

        # ---------------------------------------------------------- changeset
        cs = ChangeSet()
        if labels_meta_changed:
            cs.meta["labels_fp"] = self.labels_fp
        for sid in sorted(set(old.sources) | set(sources)):
            before, after = old.sources.get(sid), sources.get(sid)
            if after is None:
                cs.source_deletes.append(sid)
            elif before != after:
                cs.source_upserts.append(after)

        def diff(kind: str, new: dict[str, Any], ids: Iterable[str]) -> None:
            olds = old.of(kind)
            for aid in sorted(set(ids)):
                before, after = olds.get(aid), new.get(aid)
                if after is None:
                    if before is not None:
                        cs.deletes.append((aid, kind))
                        cs.edges[aid] = []
                elif before is None or before.state_hash != after.state_hash:
                    cs.upserts.append(after)
                    if before is None or before.deps() != after.deps():
                        cs.edges[aid] = after.deps()

        all_or = (lambda kind, new, ids: set(old.of(kind)) | set(new)) if full else (lambda kind, new, ids: ids)
        diff("passage", passages, all_or("passage", passages, removed_pids | set(added) | reheaded | reannotated))
        diff("claim", claims, all_or("claim", claims, touched_claims))
        diff("entity", entities, all_or("entity", entities, touched_entities))
        diff("relationship", rels, all_or("relationship", rels, touched_rels))
        diff("page", pages, all_or("page", pages, candidates_page_ids(candidates)))
        diff("summary", summaries, all_or("summary", summaries, {summary_id_for(t) for t in topics}))
        diff("index", {INDEX_ID: index} if index else {}, {INDEX_ID})

        self._conflicts(cs, report, claims, passages, sources, entities, touched_claims, reheaded, renamed_sources,
                        passages_by_source, claims_by_passage, full)
        self._links(cs, report, sources, sr, doc_links, passages, full)

        report.counts.update({
            "passages_added": len(added),
            "passages_removed": len(removed_pids),
            "claims_touched": len(touched_claims),
            "entities_touched": len(touched_entities),
            "relationships_touched": len(touched_rels),
            "pages_considered": len(page_plans),
            "summaries_considered": len(plans),
            "sources_total": len(sources),
            "pages_total": len(pages),
            "claims_total": len(claims),
            "entities_total": len(entities),
        })

        new_state = KBState(sources=sources, config_fingerprint=self.config_fingerprint)
        new_state.artifacts = {
            "passage": passages, "claim": claims, "entity": entities, "relationship": rels,  # type: ignore[dict-item]
            "page": pages, "summary": summaries, "index": {INDEX_ID: index} if index else {},  # type: ignore[dict-item]
        }
        return cs, new_state

    # ============================================================== helpers
    def _check_claims(self, checker: Any, added: dict[str, PassageArt], results: dict[str, list[ExtractedClaim] | None],
                      report: BuildReport) -> None:
        """The claim check (dakc.providers.check): drop the claims a passage does not support,
        and add to a claim's evidence the sentences it needs but did not cite. Verdicts are
        cached by checker, passage text, heading and claims, and flushed as they are made."""
        def key(pid: str) -> str:
            p = added[pid]
            return h(json.dumps([checker.fingerprint, p.text_hash, p.heading,
                                 [[c.text, list(c.evidence)] for c in results[pid] or ()]]))

        todo = sorted(pid for pid in added if results.get(pid))
        keys = {pid: key(pid) for pid in todo}
        cached = self.store.cache_get_many(set(keys.values()))
        pending: list[tuple[str, Any]] = []
        try:
            for pid in todo:
                claims_ = results[pid] or []
                if keys[pid] in cached:
                    verdicts = [(tuple(e) if e is not None else None, bool(w)) for e, w in cached[keys[pid]]]
                else:
                    self.fault.tick("check")
                    verdicts = [(v.evidence, v.widened) for v in checker.check(added[pid].text, added[pid].heading, claims_)]
                    pending.append((keys[pid], [[list(e) if e is not None else None, w] for e, w in verdicts]))
                    if len(pending) >= 512:
                        self.store.cache_put_many(pending, checker.fingerprint)
                        pending.clear()
                kept = []
                for c, (evidence, widened) in zip(claims_, verdicts):
                    if evidence is None:
                        report.op("claim_rejected", pid)
                        continue
                    if widened:
                        report.op("claim_evidence_widened", pid)
                    kept.append(replace(c, evidence=evidence))
                report.counts["claims_checked"] = report.counts.get("claims_checked", 0) + len(claims_)
                results[pid] = kept
        finally:
            if pending:
                self.store.cache_put_many(pending, checker.fingerprint)
        if report.n("claim_rejected"):
            report.notes.append(f"claim check: {report.n('claim_rejected')} of {report.counts.get('claims_checked', 0)} "
                                "claims rejected (their passage does not support them)")

    def _map(self, fn: Callable[[T], R], items: list[T], concurrent: bool, point: str) -> Iterator[tuple[T, R]]:
        """Run provider calls, concurrently when they are LLM calls, yielding (item, result) in input
        order as each completes, so callers can keep paid work (the extraction cache) as they go.

        If a call fails, calls that have not started are cancelled, the result of every call that
        did complete is still yielded, and then the first error is raised. A retry therefore never
        pays twice for work that succeeded, and a failed build does not keep spending."""
        if not (concurrent and self.jobs > 1 and len(items) > 1):
            for it in items:
                self.fault.tick(point)
                yield it, fn(it)
            return
        with ThreadPoolExecutor(max_workers=self.jobs) as pool:
            futures = [pool.submit(fn, it) for it in items]
            error: BaseException | None = None
            try:
                for it, fut in zip(items, futures):
                    if error is None:
                        try:
                            self.fault.tick(point)
                        except BaseException as exc:
                            error = exc
                    try:
                        res = fut.result()
                    except BaseException as exc:  # includes CancelledError for calls cancelled below
                        if error is None:
                            error = exc
                        for f in futures:
                            f.cancel()
                        continue
                    if error is not None:
                        for f in futures:
                            f.cancel()
                    yield it, res
            finally:
                for f in futures:  # an early exit by the caller: do not start more paid calls
                    f.cancel()
            if error is not None:
                raise error

    # ============================================================ conflicts
    def _conflicts(self, cs: ChangeSet, report: BuildReport, claims, passages, sources, entities, touched_claims, reheaded,
                   renamed_sources, passages_by_source, claims_by_passage, full: bool) -> None:
        """Keep the conflict findings current (RFC 0002). Advisory: nothing here changes a claim or a page.

        Each claim occurrence is indexed by its comparable keys (its property frame, its
        negation form). Only claims whose occurrences changed are re-parsed, and only the
        properties they touch are judged again; everything is rebuilt when the detector,
        the scope rules or the aliases change. With the verifier on, pairs of claims the
        rules cannot compare are judged by a model (:meth:`_verified`)."""
        conn = self.store.conn
        reindex_all = full or self.store.get_meta("conflicts_fp") != self.conflicts_fp
        if reindex_all:
            affected = set(claims)
        else:
            affected = set(touched_claims)
            for pid in reheaded:
                affected |= claims_by_passage.get(pid, set())
            for sid in renamed_sources:
                for pid in passages_by_source.get(sid, ()):
                    affected |= claims_by_passage.get(pid, set())

        def chunks(items: list[str], n: int = 500):
            for i in range(0, len(items), n):
                yield items[i:i + n]

        current: dict[str, tuple[str, str, str]] = {}
        new: dict[str, tuple[str, str, str]] = {}
        new_rows: list = []
        if affected or reindex_all:
            old_keys: set[str] = set()
            if reindex_all:
                old_keys = {k for (k,) in conn.execute("SELECT DISTINCT key FROM conflict_index")}
            else:
                for ch in chunks(sorted(affected)):
                    old_keys |= {k for (k,) in conn.execute(
                        f"SELECT DISTINCT key FROM conflict_index WHERE claim_id IN ({','.join('?' * len(ch))})", ch)}
            new_rows = index_rows(self._occurrences(sorted(affected), claims, passages, sources), self.conflict_rules,
                                  self.alias_map)
            touched_keys = old_keys | {r[0] for r in new_rows}

            members: dict[str, list] = defaultdict(list)
            for r in new_rows:
                members[r[0]].append(r)
            if not reindex_all:
                for ch in chunks(sorted(touched_keys)):
                    for row in conn.execute(
                            f"SELECT key, claim_id, passage_id, value, polarity, scope, path, heading, sentence FROM conflict_index "
                            f"WHERE key IN ({','.join('?' * len(ch))})", ch):
                        if row[1] not in affected:
                            members[row[0]].append(tuple(row))
            if reindex_all:
                rows = conn.execute("SELECT id, key, kind, payload FROM conflicts WHERE to_build IS NULL AND key NOT LIKE ?",
                                    (cverify.PAIR_PREFIX + "%",))
                current = {i: (k, kind, pl) for i, k, kind, pl in rows}
            else:
                for ch in chunks(sorted(touched_keys)):
                    for i, k, kind, pl in conn.execute(
                            f"SELECT id, key, kind, payload FROM conflicts WHERE to_build IS NULL AND key IN ({','.join('?' * len(ch))})", ch):
                        current[i] = (k, kind, pl)
            for key in sorted(touched_keys):
                f = judge(key, members.get(key, []))
                if f is not None:
                    new[f.id] = (key, f.kind, json.dumps(f.payload(), sort_keys=True, ensure_ascii=False))
            if reindex_all:
                # A full rebuild recomputes the index; it is rewritten only if it differs, so a
                # build with nothing to do stays a no-op.
                stored = sorted(tuple(r) for r in conn.execute(
                    "SELECT key, claim_id, passage_id, value, polarity, scope, path, heading, sentence FROM conflict_index"))
                if stored != sorted(new_rows):
                    cs.conflict_index_reset = True
                    cs.conflict_index_rows = new_rows
                if self.store.get_meta("conflicts_fp") != self.conflicts_fp:
                    cs.meta["conflicts_fp"] = self.conflicts_fp
            else:
                cs.conflict_index_claims = sorted(affected)
                cs.conflict_index_rows = new_rows

        # Findings made from verifier verdicts are recomputed in full: there are few of them,
        # and they follow from the current claims and the verdicts on record.
        current.update({i: (k, kind, pl) for i, k, kind, pl in conn.execute(
            "SELECT id, key, kind, payload FROM conflicts WHERE to_build IS NULL AND key LIKE ?", (cverify.PAIR_PREFIX + "%",))})
        new.update(self._verified(cs, report, claims, passages, sources, entities, touched_claims, affected, new_rows))

        open_kinds = {i: k for i, k in conn.execute(
            "SELECT id, kind FROM conflicts WHERE to_build IS NULL AND kind IN ('conflict', 'possible')")}
        for fid in sorted(set(current) | set(new)):
            before, after = current.get(fid), new.get(fid)
            was, now = bool(before and before[1] in OPEN_KINDS), bool(after and after[1] in OPEN_KINDS)
            if after is None:
                cs.conflict_deletes.append(fid)
            elif before != after:
                cs.conflict_upserts.append((fid, *after))
            if now:
                open_kinds[fid] = after[1]  # type: ignore[index]
            else:
                open_kinds.pop(fid, None)
            if fid in self.conflicts_accepted:
                continue
            if now and not was:
                report.op("conflict_found", fid)
            elif was and not now:
                report.op("conflict_resolved", fid)
        unaccepted = {i: k for i, k in open_kinds.items() if i not in self.conflicts_accepted}
        report.counts["conflicts_open"] = len(unaccepted)
        if self.verifier_settings is not None:
            report.counts["possible_conflicts_open"] = sum(1 for k in unaccepted.values() if k == "possible")

    # ================================================================ links
    def _links(self, cs: ChangeSet, report: BuildReport, sources, sr: ScanResult, doc_links, passages, full: bool) -> None:
        """Keep the broken-link findings current. Each document's links and anchors are kept in
        ``link_index`` and re-read only when the document is; every link is judged again when
        anything changed, which is milliseconds even for thousands of links."""
        conn = self.store.conn
        reindex_all = full or self.store.get_meta("links_fp") != dlinks.LINKS_VERSION
        if not (reindex_all or doc_links or sr.deleted or sr.renamed):
            report.counts["links_broken"] = conn.execute("SELECT COUNT(*) FROM links WHERE to_build IS NULL").fetchone()[0]
            return
        index: dict[str, dlinks.DocLinks] = {}
        if not reindex_all:
            index = {sid: dlinks.DocLinks.from_json(ln, an) for sid, ln, an in conn.execute(
                "SELECT source_id, links, anchors FROM link_index")}
        else:
            for sid, rec in sources.items():
                if sid not in doc_links:  # unchanged documents: read again for their links
                    raw = self.sources.read_current(rec.path)
                    try:
                        doc_links[sid] = dlinks.extract(raw, rec.type) if raw is not None else dlinks.DocLinks()
                    except Exception:
                        doc_links[sid] = dlinks.DocLinks()
            # rewritten only if it differs, so a full rebuild with nothing to do stays a no-op
            fresh = {sid: dl.to_json() for sid, dl in doc_links.items() if sid in sources}
            stored = {sid: (ln, an) for sid, ln, an in conn.execute("SELECT source_id, links, anchors FROM link_index")}
            if fresh != stored:
                cs.link_index_reset = True
                cs.link_index_upserts = [(sid, *v) for sid, v in sorted(fresh.items())]
            if self.store.get_meta("links_fp") != dlinks.LINKS_VERSION:
                cs.meta["links_fp"] = dlinks.LINKS_VERSION
            index = {sid: dl for sid, dl in doc_links.items() if sid in sources}
        for sid in list(index):
            if sid not in sources:
                index.pop(sid)
                cs.link_index_deletes.append(sid)
        if not reindex_all:
            for sid, dl in doc_links.items():
                if sid in sources:
                    index[sid] = dl
                    cs.link_index_upserts.append((sid, *dl.to_json()))
        found = dlinks.check(index, {sid: rec.path for sid, rec in sources.items()},
                             *link_history(conn, sources, passages, sr.renamed))
        current = {i: pl for i, pl in conn.execute("SELECT id, payload FROM links WHERE to_build IS NULL")}
        new = {i: json.dumps(b.payload(), sort_keys=True, ensure_ascii=False) for i, b in found.items()}
        for lid in sorted(set(current) | set(new)):
            if lid not in new:
                cs.link_deletes.append(lid)
                report.op("link_fixed", lid)
            elif current.get(lid) != new[lid]:
                cs.link_upserts.append((lid, new[lid]))
                if lid not in current:
                    report.op("link_broken", lid)
        report.counts["links_broken"] = len(new)

    @staticmethod
    def _occurrences(ids, claims, passages, sources) -> list[tuple[Occurrence, tuple[str, ...], str]]:
        out = []
        for cid in ids:
            c = claims.get(cid)
            if c is None:
                continue
            for pid, surface, mentions, _ev in c.supports:
                p = passages[pid]
                out.append((Occurrence(cid, pid, sources[p.source_id].path, p.heading, surface), tuple(mentions), c.text))
        return out

    def _verified(self, cs: ChangeSet, report: BuildReport, claims, passages, sources, entities, touched_claims,
                  affected, new_rows) -> dict[str, tuple[str, str, str]]:
        """Findings from the conflict verifier: {id: (key, kind, payload)}. Judges candidate
        pairs that involve new claims (all claims when the verifier was just turned on or
        changed, or when an earlier build left pairs unchecked), at most ``max_checks`` per
        build, and caches every verdict as it arrives."""
        st, V = self.verifier_settings, self.provider.verifier
        stored_fp = self.store.get_meta("verifier_fp") or ""
        if st is None or V is None:
            if st is not None:
                report.notes.append("the conflict verifier is on, but this provider has none: no pairs checked")
            if stored_fp:
                cs.meta["verifier_fp"] = ""
            return {}
        vf = V.fingerprint
        if stored_fp != vf:
            cs.meta["verifier_fp"] = vf
        backfill = self.store.get_meta("verifier_complete") != vf
        new_claims = set(claims) if backfill else {c for c in touched_claims if c in claims}

        # what each claim is compared by
        keys: dict[str, set[str]] = defaultdict(set)
        for r in new_rows:
            keys[r[1]].add(r[0])

        subjects = cverify.Subjects.of(entities, self.alias_map)

        def subjects_of(cid: str) -> tuple[str, ...]:
            return tuple(sorted(subjects.of_claim.get(cid, ())))

        wanted = set(new_claims)
        for c in new_claims:
            for g in subjects_of(c):
                wanted.update(subjects.members[g])
        stale = sorted(c for c in wanted if c not in affected and c in claims)
        for i in range(0, len(stale), 500):
            ch = stale[i:i + 500]
            for cid, key in self.store.conn.execute(
                    f"SELECT claim_id, key FROM conflict_index WHERE claim_id IN ({','.join('?' * len(ch))})", ch):
                keys[cid].add(key)
        info: dict[str, cverify.ClaimInfo] = {}
        for c in wanted:
            if c not in claims or not keys.get(c):  # instructions and fragments: nothing to compare
                continue
            claim = claims[c]
            info[c] = cverify.ClaimInfo(claim.text, frozenset(sources[passages[p].source_id].path for p in claim.passage_ids),
                                        subjects_of(c), cverify.words(claim.text), frozenset(keys[c]))
        members = {g: subjects.members[g] for c in new_claims if c in info for g in info[c].entities}
        cands = cverify.candidates(new_claims, info, members, st.per_entity)
        report.counts["conflict_candidates"] = len(cands)

        cached = self.store.cache_get_many([cverify.cache_key(vf, a, b) for _, a, b in cands])
        todo = [(a, b) for _, a, b in cands if cverify.cache_key(vf, a, b) not in cached]
        to_check, left = todo[:st.max_checks], len(todo) - min(len(todo), st.max_checks)
        batches = [to_check[i:i + st.pairs_per_call] for i in range(0, len(to_check), st.pairs_per_call)]
        fresh: list[dict[str, Any]] = []
        if self.dry_run and not V.free:
            report.exact = False
            report.planned_llm_calls["verify"] = len(batches)
        else:
            pending: list[tuple[str, Any]] = []
            try:
                for batch, res in self._map(lambda b: V.judge([(claims[a].text, claims[x].text) for a, x in b]),
                                            batches, V.is_llm, "verify"):
                    report.usage.add("verify", llm=V.is_llm, input_tokens=res.input_tokens,
                                     output_tokens=res.output_tokens, calls=getattr(res, "calls", 1))
                    for (a, b), (verdict, reason) in zip(batch, res.verdicts):
                        if not verdict:
                            left += 1  # the model gave no verdict: asked again next build
                            continue
                        v = {"a": a, "b": b, "verdict": verdict, "reason": reason}
                        fresh.append(v)
                        if not self.dry_run:
                            pending.append((cverify.cache_key(vf, a, b), v))
            finally:
                if pending:
                    self.store.cache_put_many(pending, vf)
            report.counts["conflict_pairs_checked"] = len(fresh)
        report.counts["conflict_pairs_unchecked"] = left
        if left:
            report.notes.append(f"conflict verifier: {left} candidate pair(s) left unchecked "
                                f"([conflicts] max_checks = {st.max_checks}); the next compile checks them")
        if not self.dry_run:
            # A progress marker, like the cache, so it is written now, whatever happens to the build:
            # every candidate pair has a verdict (or the next build looks at every claim again).
            done = vf if left == 0 else ""
            if self.store.get_meta("verifier_complete") != done:
                self.store.set_meta("verifier_complete", done)

        verdicts = {(v["a"], v["b"]): v for v in cverify.load_verdicts(self.store.conn, vf)}
        verdicts.update({(v["a"], v["b"]): v for v in fresh})

        def occurrences(cid: str):
            return self._occurrences([cid], claims, passages, sources)

        out = {}
        for fid, (key, f) in cverify.findings(verdicts.values(), occurrences, subjects.shared, self.conflict_rules,
                                               self.alias_map).items():
            out[fid] = (key, f.kind, json.dumps(f.payload(), sort_keys=True, ensure_ascii=False))
        return out

    def _canonical(self, mention: str) -> str:
        return self.alias_map.get(entity_key(mention), mention)

    def _entity_ids(self, claim: ClaimArt) -> set[str]:
        return {"ent:" + entity_key(self._canonical(m)) for m in claim.mentions}

    @staticmethod
    def _pairs(eids: set[str]) -> set[str]:
        keys = sorted(e.split(":", 1)[1] for e in eids)
        return {f"rel:{a}--{b}" for i, a in enumerate(keys) for b in keys[i + 1 :]}

    @staticmethod
    def _rel_endpoints(rid: str) -> tuple[str, str]:
        a, b = rid.split(":", 1)[1].split("--", 1)
        return "ent:" + a, "ent:" + b

    def _display_name(self, eid: str, cids: set[str], claims: dict[str, ClaimArt]) -> str:
        forms: Counter[str] = Counter()
        for cid in cids:
            for m in claims[cid].mentions:
                canon = self._canonical(m)
                if "ent:" + entity_key(canon) == eid:
                    forms[canon] += 1
        return sorted(forms.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]

    @staticmethod
    def _related(eid: str, rels_by_entity: dict[str, set[str]], rels: dict[str, RelationshipArt], entities: dict[str, EntityArt]) -> list[list[str]]:
        scored = []
        for rid in rels_by_entity.get(eid, ()):
            r = rels.get(rid)
            if r is None:
                continue
            other = r.b if r.a == eid else r.a
            if other in entities:
                scored.append((-len(r.claim_ids), entities[other].name.casefold(), other, entities[other].name))
        scored.sort()
        return [[o, name] for _, _, o, name in scored[:RELATED_LIMIT]]

    def _history(self, order: list[str], claims: dict[str, ClaimArt], passages: dict[str, PassageArt],
                 sources: dict[str, SourceRecord]) -> list[str]:
        """The claims of a page that are history: every document that supports them is declared
        past by a ``[[conflicts.scope]]`` rule. A claim with any other support is current.
        Ordered by the earliest supporting path, so notes named by date read in order."""
        if not any(r.status == "past" for r in self.conflict_rules):
            return []
        out = []
        for i, c in enumerate(order):
            paths = {sources[passages[p].source_id].path for p in claims[c].passage_ids}
            for path in paths:
                if path not in self._past:
                    self._past[path] = rule_status(path, self.conflict_rules) == "past"
            if paths and all(self._past[path] for path in paths):
                out.append((min(paths), i, c))
        return [c for _, _, c in sorted(out)]

    def _labels(self, report: BuildReport, claims: dict[str, ClaimArt]) -> tuple[Callable[[str], dlabels.Label], set[str]]:
        """The label of each claim ([labels]), and the claims the model labelled in this build.

        With the model, every claim without a cached label is labelled (at most ``max_calls``
        calls per build; the rest at the next build), and each label is cached as it arrives,
        by the claim, its entities and the labeller's fingerprint. A claim the model has not
        labelled, because of the limit or a failed call, is labelled by the patterns."""
        L = self.labeller
        if L is None:
            empty = dlabels.Label()
            return (lambda c: empty), set()
        rules = L if isinstance(L, dlabels.RulesLabeller) else dlabels.RulesLabeller(L.settings)
        memo: dict[str, dlabels.Label] = {}
        fresh: set[str] = set()
        if isinstance(L, dlabels.LLMLabeller):
            keys = {c: dlabels.cache_key(L.fingerprint, c, claims[c].mentions) for c in claims}
            cached = self.store.cache_get_many(keys.values())
            memo = {c: dlabels.Label.from_json(cached[k]) for c, k in keys.items() if k in cached}
            todo = sorted(c for c in claims if c not in memo)
            size = L.settings.batch
            batches = [todo[i:i + size] for i in range(0, len(todo), size)]
            limit = L.settings.max_calls
            left = sum(len(b) for b in batches[limit:]) if limit else 0
            batches = batches[:limit] if limit else batches
            failed, error = 0, ""
            if self.dry_run:
                report.exact = False
                report.planned_llm_calls["label"] = len(batches)
            else:
                pending: list[tuple[str, Any]] = []
                try:
                    for batch, res in self._map(lambda b: L.label([(claims[c].text, claims[c].mentions) for c in b]),
                                                batches, True, "label"):
                        if res.calls:
                            report.usage.add("label", llm=True, input_tokens=res.input_tokens,
                                             output_tokens=res.output_tokens, calls=res.calls)
                        error = error or res.error
                        for c, lab in zip(batch, res.labels):
                            if lab is None:
                                failed += 1
                                continue
                            memo[c] = lab
                            fresh.add(c)
                            pending.append((keys[c], lab.to_json()))
                finally:
                    if pending:
                        self.store.cache_put_many(pending, L.fingerprint)
                report.counts["claims_labelled"] = len(fresh)
            report.counts["claims_label_pending"] = left + failed
            if left:
                report.notes.append(f"labels: {left} claim(s) left for the next compile ([labels] max_calls = {limit}); "
                                    "until then the patterns label them")
            if failed:
                report.notes.append(f"labels: a model call failed for {failed} claim(s) ({error}); the patterns label "
                                    "them until the next compile asks again")

        def label_of(cid: str) -> dlabels.Label:
            lab = memo.get(cid)
            if lab is None:
                lab = memo[cid] = rules.label_one(claims[cid].text, claims[cid].mentions)
            return lab

        return label_of, fresh

    def _label_sections(self, current: list[str], claims: dict[str, ClaimArt],
                        label_of: Callable[[str], dlabels.Label]) -> list[tuple[str, list[tuple[int, str]]]]:
        """Sections listing a page's claims of the kinds [labels] puts on pages: (heading,
        [(citation number, claim text)]). Empty without labels, so such pages render as before."""
        if self.labeller is None:
            return []
        out = []
        for kind, heading in self.labeller.settings.sections:
            items = [(i + 1, claims[c].text) for i, c in enumerate(current) if kind in label_of(c).kinds]
            if items:
                out.append((heading, items))
        return out

    @staticmethod
    def _render_page(name: str, body: str, related: list[list[str]], citations: list[list[str]],
                     history: Sequence[str] = (), sections: Sequence[tuple[str, list[tuple[int, str]]]] = ()) -> str:
        """``citations`` covers the current claims, then the ``history`` ones, whose texts are
        listed under History with the numbers that follow the current claims'. ``sections``
        list current claims by label kind, with their citation numbers."""
        parts = [f"# {name}", "", body.strip(), ""]
        for heading, items in sections:
            parts += [f"## {heading}", ""]
            parts += [f"- {text} [^C{n}]" for n, text in items]
            parts.append("")
        if history:
            first = len(citations) - len(history) + 1
            parts += ["## History", ""]
            parts += [f"- {text} [^C{first + i}]" for i, text in enumerate(history)]
            parts.append("")
        if related:
            parts += ["## Related", ""]
            parts += [f"- [{n}]({o.split(':', 1)[1]}.md)" for o, n in related]
            parts.append("")
        parts += ["## Sources", ""]
        parts += [f"[^C{i + 1}]: {', '.join(paths)}" for i, paths in enumerate(citations)]
        return "\n".join(parts) + "\n"


def link_history(conn, sources, passages, renamed=()) -> tuple[dict[str, str], Any]:
    """(moved, renamed_anchor) for :func:`dakc.links.check`, from the store's history plus the
    state being built: documents that had another path, and sections that had another heading.
    Called after a build (``dakc verify``) it sees the same history, so it gives the same answers."""
    moved: dict[str, str] = {}
    for sid, path in conn.execute("SELECT id, path FROM sources"):
        rec = sources.get(sid)
        if rec is not None and path != rec.path:
            moved[path] = rec.path
    for sid, old_path, new_path in renamed:
        if sid in sources:
            moved[old_path] = sources[sid].path

    by_source: dict[str, dict[str, str]] = defaultdict(dict)
    for pid, p in passages.items():
        by_source[p.source_id][pid] = p.heading

    def renamed_anchor(sid: str, anchor: str):
        current = by_source.get(sid, {})
        if not current:
            return None
        history: dict[str, list[str]] = defaultdict(list)
        ids = sorted(current)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for pid, payload in conn.execute(
                    f"SELECT id, payload FROM artifacts WHERE kind='passage' AND id IN ({','.join('?' * len(chunk))}) "
                    "ORDER BY version", chunk):
                history[pid].append(json.loads(payload).get("heading", ""))
        return dlinks.anchor_renames(history, current)(anchor)

    return moved, renamed_anchor


def candidates_page_ids(entity_ids: Iterable[str]) -> set[str]:
    return {page_id_for(e) for e in entity_ids}
