"""The hearing desk: a separate interface for legal practitioners at ``/legal``.

Read-only routes under ``/legal/api`` over :mod:`dakc.legal`, and the static app. The
developer UI at ``/ui`` is not touched.
"""

from __future__ import annotations

import json
import math
import re
import threading
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from dakc.legal import ADVERSE, JURISDICTIONS, TREATMENTS, LegalIndex, _terms, index_for
from dakc.parsing import split_sentences

STATIC = Path(__file__).resolve().parent / "legal_static"
COMMENTARY = "commentary"
RELATED = 0.3  # cosine above which a finding is shown as related to a submission


def _counts(items: list[Any]) -> dict[str, int]:
    c = Counter(s.kind for s in items)
    return {k: c.get(k, 0) for k in ("holding", "observation", "submission", "view", "statement")}


def readings_info(kb: Any, ix: LegalIndex) -> dict[str, Any]:
    """How the statements were read: by the model (which, how many) or by wording."""
    from dakc.legal import readings_settings
    from dakc.legal_readings import model_of, status

    settings, fp, note = readings_settings(kb)
    by_model = sum(1 for st in ix.statements.values() if st.read_by == "model")
    run = status(kb.workspace.state_dir)
    return {"mode": "llm" if fp else "rules", "configured": settings.configured, "provider": settings.provider if fp else "",
            "model": model_of(fp), "by_model": by_model, "by_wording": len(ix.statements) - by_model,
            "running": bool(run.get("running")), "progress": [run.get("done", 0) + run.get("failed", 0), run.get("total", 0)],
            "note": note or run.get("error", "")}


def mount_legal(app: FastAPI, open_kb: Any, ws: Any) -> None:
    """Register the /legal routes on ``app``. ``open_kb`` is the app's KB dependency."""
    from fastapi import Depends

    KBDep = Depends(open_kb)

    def ix_of(kb: Any) -> LegalIndex:
        return index_for(kb)

    def warm() -> None:
        """Build the index in the background so the first visit is fast; then, with an LLM
        provider, have the model read the statements it has not read yet."""
        from dakc.kb import KnowledgeBase
        from dakc.legal_readings import read_in_background

        try:
            kb = KnowledgeBase(ws)
            try:
                index_for(kb)
            finally:
                kb.close()
        except Exception:  # noqa: BLE001 - a failed warm-up is retried on the first request
            return
        read_in_background(ws.root)

    threading.Thread(target=warm, daemon=True).start()

    def doc_or_404(ix: LegalIndex, doc: str) -> Any:
        d = ix.docs.get(doc)
        if d is None:
            raise HTTPException(404, f"no document {doc!r}")
        return d

    @app.get("/legal", include_in_schema=False)
    def legal_root():
        return RedirectResponse("/legal/")

    @app.get("/legal/api/matter")
    def matter(kb=KBDep):
        ix = ix_of(kb)
        by_doc: dict[str, list[Any]] = defaultdict(list)
        for st in ix.statements.values():
            by_doc[st.doc].append(st)
        judgments = []
        for d in ix.judgments:
            items = by_doc.get(d.id, [])
            cited = {c for st in items for c in st.cases if c != d.case}
            discussed: Counter[str] = Counter()
            if d.case:
                for st in ix.statements.values():
                    if st.doc != d.id and d.case in st.cases and not ix.docs[st.doc].judgment:
                        discussed[st.doc] += 1
            judgments.append({
                **d.to_dict(), "opinions": ix.opinions(d.id), "counts": _counts(items), "authorities": len(cited),
                "passages": len({st.passage for st in items}),
                "discussed_in": [{"doc": k, "title": ix.docs[k].title, "site": ix.docs[k].site, "group": ix.docs[k].group, "count": n}
                                 for k, n in discussed.most_common(8)],
            })
        jdocs = {d.case: d.id for d in ix.judgments if d.case}
        chain = {}
        for e in ix.edges:
            if e.src in jdocs and e.dst in jdocs and e.treatment != "referred to" and e.src != e.dst:
                key = (jdocs[e.src], jdocs[e.dst])
                if key not in chain or e.declared:
                    st = ix.statements.get(e.statement)
                    chain[key] = {"src": key[0], "dst": key[1], "treatment": e.treatment, "declared": e.declared,
                                  "read_by": st.read_by if st else "wording"}
        documents = [{**d.to_dict(), "statements": len(by_doc.get(d.id, []))} for d in ix.docs.values()]
        topics = []
        for sid, payload in kb.store.conn.execute("SELECT id, payload FROM artifacts WHERE kind='summary' AND to_build IS NULL"):
            p = json.loads(payload)
            topics.append({"id": sid, "title": p.get("title", sid), "topic": p.get("topic", ""), "body": p.get("body", "")})
        provisions = Counter(p for st in ix.statements.values() for p in st.provisions if ix.docs[st.doc].judgment)
        current = [d.id for d in ix.judgments if d.status == "current"]
        return {
            "readings": readings_info(kb, ix),
            "judgments": judgments, "chain": list(chain.values()), "documents": documents, "topics": topics,
            "current": current[-1] if current else None, "top_provisions": provisions.most_common(6),
            "totals": {"statements": len(ix.statements), "documents": len(ix.docs), "judgments": len(ix.judgments),
                       "cases": len(ix.cases), "build": ix.head},
        }

    @app.get("/legal/api/precedents")
    def precedents(kb=KBDep):
        ix = ix_of(kb)
        agg: dict[tuple[str, str, str], dict[str, Any]] = {}
        for e in ix.edges:
            if e.src == e.dst:
                continue
            k = (e.src, e.dst, e.treatment)
            a = agg.setdefault(k, {"src": e.src, "dst": e.dst, "treatment": e.treatment, "count": 0, "docs": Counter(),
                                   "opinions": Counter(), "declared": False})
            a["count"] += 1
            a["docs"][e.doc] += 1
            if e.opinion:
                a["opinions"][e.opinion] += 1
            a["declared"] = a["declared"] or e.declared
        mentions: Counter[str] = Counter()
        cited_by: dict[str, Counter[str]] = defaultdict(Counter)
        for st in ix.statements.values():
            for c in st.cases:
                mentions[c] += 1
                cited_by[c][st.doc] += 1
        used = {a["src"] for a in agg.values()} | {a["dst"] for a in agg.values()}
        nodes = []
        for cid in used:
            c = ix.cases[cid]
            nodes.append({"id": cid, "name": c.name, "year": c.year, "jurisdiction": c.jurisdiction, "doc": c.doc,
                          "adverse": ix.adverse.get(cid, ""), "mentions": mentions[cid],
                          "cited_by": dict(cited_by[cid].most_common()), "names": c.names[:8]})
        edges = [{**a, "docs": dict(a["docs"]), "opinions": dict(a["opinions"])} for a in agg.values()]
        return {"nodes": nodes, "edges": edges, "jurisdictions": JURISDICTIONS, "treatments": list(TREATMENTS),
                "judgments": [{"id": d.id, "case": d.case, "name": d.judgment["name"], "year": d.judgment["year"], "short": _short_name(ix, d),
                               "opinions": ix.opinions(d.id), "status": d.status} for d in ix.judgments]}

    @app.get("/legal/api/case/{case_id}")
    def case(case_id: str, kb=KBDep):
        ix = ix_of(kb)
        c = ix.cases.get(case_id)
        if c is None:
            raise HTTPException(404, f"no case {case_id!r}")
        sts = [st for st in ix.statements.values() if case_id in st.cases]
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for st in sts:
            groups[st.doc].append(st.card(ix))
        treat = defaultdict(list)
        for e in ix.edges:
            if e.dst == case_id and e.src != case_id:
                treat[e.doc].append({"by": e.src, "by_name": ix.cases[e.src].name, "treatment": e.treatment,
                                     "statement": e.statement, "opinion": e.opinion, "declared": e.declared})
        order = sorted(groups, key=lambda k: (not ix.docs[k].judgment, ix.docs[k].path))
        return {"case": {"id": c.id, "name": c.name, "names": c.names, "year": c.year, "jurisdiction": c.jurisdiction,
                         "doc": c.doc, "adverse": ix.adverse.get(c.id, "")},
                "by_doc": [{"doc": ix.docs[k].to_dict(), "statements": groups[k], "treatments": treat.get(k, [])} for k in order],
                "treats": [{"dst": e.dst, "name": ix.cases[e.dst].name, "treatment": e.treatment, "statement": e.statement}
                           for e in ix.edges if e.src == case_id and e.dst != case_id and e.treatment != "referred to"]}

    @app.get("/legal/api/authority")
    def authority(kb=KBDep, q: str = "", doc: str | None = None, provision: str | None = None,
                  limit: int = Query(80, ge=1, le=300)):
        ix = ix_of(kb)
        if not q.strip() and not provision:
            return {"q": q, "terms": [], "groups": {}, "total": 0}
        docs = {doc} if doc else None
        hits = ix.search(q, limit=limit, docs=docs, provision=provision)
        groups: dict[str, list[dict[str, Any]]] = {k: [] for k in ("law", "authorities", "history", "submissions", "commentary")}
        seen: dict[tuple[str, str], dict[str, Any]] = {}
        for score, st in hits:
            key = (st.doc, re.sub(r"\W+", " ", (st.quote or st.text).lower()).strip())
            if key in seen:  # the same sentence read twice (two claims, or two speakers named)
                seen[key].setdefault("also", []).append(st.speaker or st.opinion)
                continue
            card = st.card(ix) | {"score": round(score, 2)}
            seen[key] = card
            d = ix.docs[st.doc]
            if not d.judgment:
                groups["commentary"].append(card)
            elif st.kind == "submission":
                groups["submissions"].append(card)
            elif d.status == "past":
                groups["history"].append(card)
            elif st.cited_holding:
                groups["authorities"].append(card)
            else:
                groups["law"].append(card)
        return {"q": q, "terms": list(dict.fromkeys(_terms(q))), "groups": groups, "total": len(hits)}

    @app.get("/legal/api/arguments")
    def arguments(doc: str, kb=KBDep):
        ix = ix_of(kb)
        d = doc_or_404(ix, doc)
        sts = [st for st in ix.statements.values() if st.doc == doc]
        subs = [st for st in sts if st.kind == "submission"]
        finds = [st for st in sts if st.kind in ("holding", "observation") and not st.cited_holding
                 and not re.match(r"(?:A|The) (?:quoted|cited) passage", st.text)]
        # Related findings for each submission: TF-IDF cosine against the Court's own findings.
        df, n = ix.df, max(1, len(ix.terms))

        def vec(sid: str) -> dict[str, float]:
            v = {t: f * math.log(n / (1 + df[t])) for t, f in ix.terms[sid].items() if df[t] < n * 0.05}
            norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
            return {t: x / norm for t, x in v.items()}
        fvecs = [(f, vec(f.id)) for f in finds]
        used: set[str] = set()
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        names: dict[str, Counter[str]] = defaultdict(Counter)
        for st in subs:
            sv = vec(st.id)
            scored = sorted(((sum(x * fv.get(t, 0.0) for t, x in sv.items()), f.id) for f, fv in fvecs), reverse=True)[:3]
            answers = [fid for sc, fid in scored if sc >= RELATED]
            used.update(answers)
            key = _speaker_key(st.speaker)
            names[key][st.speaker or "Unnamed"] += 1
            groups[key].append(st.card(ix) | {"answers": answers})
        speakers = sorted(({"speaker": names[k].most_common(1)[0][0], "items": v} for k, v in groups.items()),
                          key=lambda g: -len(g["items"]))
        by_op: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for st in finds:
            if st.kind == "holding" or st.id in used:
                by_op[st.opinion or "The Court"].append(st.card(ix))
        return {"doc": d.to_dict(), "speakers": speakers,
                "findings": [{"opinion": k, "items": v} for k, v in by_op.items()],
                "observations": sum(1 for st in finds if st.kind == "observation")}

    @app.get("/legal/api/provisions")
    def provisions(kb=KBDep, limit: int = Query(30, ge=1, le=200)):
        ix = ix_of(kb)
        cells: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
        total: Counter[str] = Counter()
        for st in ix.statements.values():
            col = st.doc if ix.docs[st.doc].judgment else COMMENTARY
            for p in st.provisions:
                cells[p][col][st.kind] += 1
                total[p] += 1
        rows = [{"key": p, "total": n, "cells": {c: dict(k) for c, k in cells[p].items()}} for p, n in total.most_common(limit)]
        cols = [{"id": d.id, "name": d.judgment["name"], "year": d.judgment["year"], "status": d.status,  # type: ignore[index]
                 "status_label": d.status_label} for d in ix.judgments]
        return {"columns": cols + [{"id": COMMENTARY, "name": "Commentary", "year": None, "status": "", "status_label": ""}],
                "rows": rows}

    @app.get("/legal/api/provision")
    def provision(key: str, kb=KBDep):
        ix = ix_of(kb)
        out: dict[str, list[Any]] = defaultdict(list)
        for st in ix.statements.values():
            if key in st.provisions:
                out[st.doc if ix.docs[st.doc].judgment else COMMENTARY].append(st)
        rank = {"holding": 0, "observation": 1, "submission": 2, "view": 3, "statement": 4}
        cols = []
        for d in [*ix.judgments, None]:
            k = d.id if d else COMMENTARY
            items = sorted(out.get(k, []), key=lambda s: (rank[s.kind], s.para or 0))
            cols.append({"doc": d.to_dict() if d else {"id": COMMENTARY, "title": "Commentary"},
                         "counts": _counts(items), "items": [s.card(ix) for s in items[:60]], "more": max(0, len(items) - 60)})
        return {"key": key, "columns": cols}

    @app.get("/legal/api/bench")
    def bench(doc: str, kb=KBDep):
        ix = ix_of(kb)
        d = doc_or_404(ix, doc)
        sts = [st for st in ix.statements.values() if st.doc == doc]
        ops = []
        for op in ix.opinions(doc) or [""]:
            mine = [st for st in sts if st.opinion == op]
            auth: dict[str, Counter[str]] = defaultdict(Counter)
            for e in ix.edges:
                if e.doc == doc and e.opinion == op and e.src == d.case and e.dst != d.case:
                    auth[e.dst][e.treatment] += 1
            provs = Counter(p for st in mine for p in st.provisions)
            ops.append({
                "opinion": op or "The Court", "counts": _counts(mine), "paragraphs": len({st.para for st in mine if st.para}),
                "holdings": [st.card(ix) for st in mine if st.kind == "holding" and not st.cited_holding],
                "observations": len([st for st in mine if st.kind == "observation"]),
                "authorities": sorted(({"case": c, "name": ix.cases[c].name, "year": ix.cases[c].year,
                                        "jurisdiction": ix.cases[c].jurisdiction, "adverse": ix.adverse.get(c, ""),
                                        "treatments": dict(t), "n": sum(t.values())} for c, t in auth.items()),
                                      key=lambda a: -a["n"]),
                "provisions": provs.most_common(8),
            })
        return {"doc": d.to_dict(), "opinions": ops}

    @app.get("/legal/api/risks")
    def risks(kb=KBDep):
        ix = ix_of(kb)
        conflicts = [c.to_dict() for c in kb.conflicts()]
        past = []
        for d in ix.judgments:
            if d.status != "past":
                continue
            items = [st.card(ix) for st in ix.statements.values() if st.doc == d.id and st.kind == "holding"]
            past.append({"doc": d.to_dict(), "items": items})
        still: dict[str, Counter[str]] = defaultdict(Counter)
        for e in ix.edges:
            if e.dst in ix.adverse and e.treatment not in ADVERSE and ix.docs[e.doc].status == "current":
                still[e.dst][e.doc] += 1
        adverse = []
        for cid, label in ix.adverse.items():
            c = ix.cases[cid]
            evidence = [ix.statements[e.statement].card(ix) for e in ix.edges
                        if e.dst == cid and e.treatment in ADVERSE and e.statement][:4]
            adverse.append({"case": cid, "name": c.name, "year": c.year, "label": label, "doc": c.doc,
                            "evidence": evidence,
                            "still_cited": [{"doc": k, "title": ix.docs[k].title, "n": n} for k, n in still[cid].most_common()]})
        scoped = len(kb.conflicts(scoped=True)) - len(conflicts)
        return {"conflicts": conflicts, "scoped": max(0, scoped), "past_holdings": past, "adverse": adverse}

    @app.get("/legal/api/changes")
    def changes(kb=KBDep, since: int | None = None):
        ix = ix_of(kb)
        store = kb.store
        builds = [b.to_dict() for b in kb.builds(50)]
        committed = [b for b in builds if b["status"] == "committed"]
        if since is None:
            since = committed[1]["id"] if len(committed) > 1 else 0
        conn = store.conn

        def sources_at(n: int) -> dict[str, tuple[str, str]]:
            return {r[0]: (r[1], r[2]) for r in conn.execute(
                "SELECT id, path, raw_hash FROM sources WHERE from_build<=? AND (to_build IS NULL OR to_build>?)", (n, n))}
        old, new = sources_at(since), sources_at(store.head)
        added = [new[k][0] for k in new.keys() - old.keys()]
        removed = [old[k][0] for k in old.keys() - new.keys()]
        changed = [new[k][0] for k in new.keys() & old.keys() if new[k][1] != old[k][1]]
        diff = kb.diff(since).changes if since != store.head else {}
        kinds = {k: dict(Counter(c for _, c in v)) for k, v in diff.items()}
        moved = 0
        for pid, change in diff.get("page", []):
            if change != "updated":
                continue
            before = conn.execute("SELECT payload FROM artifacts WHERE id=? AND from_build<=? AND (to_build IS NULL OR to_build>?)",
                                  (pid, since, since)).fetchone()
            now = conn.execute("SELECT payload FROM artifacts WHERE id=? AND to_build IS NULL", (pid,)).fetchone()
            if before and now:
                moved += max(0, len(json.loads(now[0]).get("history", ())) - len(json.loads(before[0]).get("history", ())))
        by_path = {d.path: d for d in ix.docs.values()}
        return {"builds": builds, "since": since, "head": store.head,
                "documents": {"added": sorted(added), "removed": sorted(removed), "changed": sorted(changed)},
                "judgments_added": [by_path[p].to_dict() for p in sorted(added) if p in by_path and by_path[p].judgment],
                "kinds": kinds, "moved_to_history": moved}

    @app.get("/legal/api/passage/{pid}")
    def passage(pid: str, kb=KBDep):
        ix = ix_of(kb)
        p = ix.passages.get(pid)
        if p is None:
            raise HTTPException(404, f"no passage {pid!r}")
        d = ix.docs[p["doc"]]
        return {"id": pid, "heading": p["heading"], "doc": d.to_dict(), "sentences": split_sentences(p["text"])}

    @app.middleware("http")
    async def _no_stale_ui(request, call_next):  # a reload always gets the current app files
        response = await call_next(request)
        if request.url.path.startswith("/legal"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    app.mount("/legal", StaticFiles(directory=STATIC, html=True), name="legal")


def _short_name(ix: LegalIndex, d: Any) -> str:
    """How the record names a judgment for short ("Naz", "Koushal", "Navtej"): the word of its
    first party the statements use on its own most often. Within 10% of the most used, the
    earlier word wins ("Navtej" over "Johar")."""
    first = re.split(r"\s+(?:v\.?|vs\.?|versus)\s+", d.judgment["name"], maxsplit=1, flags=re.I)[0]
    words = [w for w in re.findall(r"[A-Z][a-z]{2,}", first)
             if w.lower() not in ("the", "and", "foundation", "union", "state", "singh", "kumar", "devi", "lal")]
    if not words:
        return first
    counts: Counter[str] = Counter()
    for st in ix.statements.values():
        for w in words:
            if w not in st.text:
                continue
            for m in re.finditer(rf"\b{w}\b", st.text):
                near = st.text[max(0, m.start() - 14):m.start()].split()[-1:] + st.text[m.end():m.end() + 14].split()[:1]
                if not any(x.strip(".,'’s") in words for x in near):
                    counts[w] += 1
    if not counts:
        return words[0]
    top = max(counts.values())
    return next(w for w in words if counts[w] >= 0.9 * top)


_SPEAKER_DROP = re.compile(r"\b(?:the|learned|senior|counsel|appearing|for|on behalf of|ld\.?|sr\.?|advocate|shri|mr\.?|ms\.?|"
                           r"smt\.?|also|has|had|have|further)\b", re.I)


def _speaker_key(speaker: str) -> str:
    k = _SPEAKER_DROP.sub(" ", speaker.lower())
    k = re.sub(r"[^a-z0-9 ]+", " ", k)
    k = re.sub(r"s\b", "", " ".join(k.split()))  # petitioners -> petitioner
    return k or "unnamed"
