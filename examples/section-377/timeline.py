"""Build the Section 377 knowledge base the way the case unfolded, one compile per stage.

    python examples/section-377/fetch.py                      # the documents, once
    python examples/section-377/timeline.py                   # free: the heuristic provider
    python examples/section-377/timeline.py --provider claude-code --model haiku --jobs 6

Stages:

1. July 2009: the Delhi High Court reads down Section 377 (Naz Foundation).
2. December 2013: the Supreme Court reverses it (Koushal). The 2009 judgment is declared past.
3. September 2018: a five-judge bench overrules Koushal (Navtej Singh Johar). 2013 is declared past.
4. Commentary: Wikipedia and articles written after 2018.

Each stage adds its documents to the workspace and compiles incrementally. A claim that only
past judgments state moves to the History section of its page. The report of every stage is
written to results/timeline-<provider>.json: what was extracted, what was rebuilt, what was
left alone, model calls and time.

A stage that fails on a transient error (rate or usage limit, lost connection) is retried after a
pause. Extractions already made are cached, so a retry pays only for what is left. A stage that
committed is not built again when the script is re-run.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

import dakc
from dakc.errors import CompileFailed

HERE = Path(__file__).resolve().parent
CORPUS = HERE / ".work" / "knowledge"  # written by fetch.py

PAST_2009 = ("judgments/2009-*", "reversed by the Supreme Court in Koushal (2013)")
PAST_2013 = ("judgments/2013-*", "overruled by the Supreme Court in Navtej Singh Johar (2018)")
STAGES = [
    {"name": "2009: Naz Foundation (Delhi High Court)", "add": ["judgments/2009-delhi-high-court-naz-foundation.md"],
     "past": []},
    {"name": "2013: Koushal (Supreme Court) reverses Naz", "add": ["judgments/2013-supreme-court-koushal.md"],
     "past": [PAST_2009]},
    {"name": "2018: Navtej Singh Johar (Supreme Court, five judges) overrules Koushal",
     "add": ["judgments/2018-supreme-court-navtej-singh-johar.md"], "past": [PAST_2009, PAST_2013]},
    {"name": "Commentary: Wikipedia and articles", "add": ["wikipedia/", "articles/"], "past": [PAST_2009, PAST_2013]},
]
WATCH = ["Section 377", "Naz Foundation", "Supreme Court of India"]  # pages whose lead is recorded after each stage
WAITS = [120, 300, 600, 900, 1800, 1800, 1800, 1800, 1800, 1800, 1800, 1800]  # seconds; about 4 hours in all


def config(provider: str, model: str | None, jobs: int, past: list[tuple[str, str]]) -> str:
    lines = ["[dakc]", 'source_dir = "knowledge"', f'provider = "{provider}"', f"jobs = {jobs}", ""]
    if provider == "claude-code":
        lines += ["[provider.claude-code]", f'model = "{model or "haiku"}"', "retries = 3", "timeout = 300", ""]
    elif model:
        lines += [f"[provider.{provider}]", f'model = "{model}"', ""]
    for pattern, label in past:
        lines += ["[[conflicts.scope]]", f'path = "{pattern}"', 'status = "past"', f'label = "{label}"', ""]
    return "\n".join(lines)


def add(ws: Path, item: str) -> None:
    src, dst = CORPUS / item, ws / "knowledge" / item
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def compile_with_retries(ws: Path, log) -> dakc.compiler.BuildReport:
    for attempt, wait in enumerate([0, *WAITS]):
        if wait:
            log(f"  waiting {wait // 60} min before retry {attempt}")
            time.sleep(wait)
        try:
            with dakc.open(ws) as kb:
                return kb.compile()
        except CompileFailed as err:
            cause = err.__cause__
            if not getattr(cause, "transient", False):
                raise
            log(f"  transient failure: {str(cause)[:200]}")
    raise SystemExit("gave up: the provider kept failing")


def snapshot(ws: Path) -> dict:
    with dakc.open(ws) as kb:
        status = kb.status()
        conflicts = kb.conflicts(scoped=True)
        watched = {}
        for q in WATCH:
            hits = kb.artifacts("page", query=q, limit=1)
            if hits:
                page = kb.read(hits[0].id)
                watched[q] = {"page": hits[0].id, "title": page.title, "lead": page.metadata.get("lead", "")}
    pages = list((ws / "wiki" / "pages").glob("*.md"))
    history = [p.name for p in pages if "\n## History" in p.read_text(encoding="utf-8")]
    return {
        "artifacts": status.to_dict().get("counts", {}),
        "pages": len(pages),
        "pages_with_history": len(history),
        "conflicts_open": sum(1 for c in conflicts if c.kind == "conflict"),
        "differences_scoped": sum(1 for c in conflicts if c.kind != "conflict"),
        "watched": watched,
    }


def summary(rep, pages_before: int) -> dict:
    d = rep.to_dict()
    ops = d["operation_counts"]
    touched = sum(ops.get(k, 0) for k in ("regenerate_page", "rerender_page", "cutoff_page", "delete_page"))
    return {
        "build": d["build_id"],
        "status": d["status"],
        "seconds": round(d["duration_s"], 1),
        "sources_new": d["scan"].get("new", 0),
        "passages_extracted": ops.get("reextract", 0),
        "claims_new": ops.get("new_claim", 0),
        "claims_retracted": ops.get("retract_claim", 0),
        "pages_written": ops.get("regenerate_page", 0),
        "page_sections_written": ops.get("regenerate_section", 0),
        "pages_rerendered": ops.get("rerender_page", 0),
        "pages_checked_unchanged": ops.get("cutoff_page", 0),
        "pages_untouched": max(pages_before - touched, 0),
        "usage": d["usage"],
        "operation_counts": ops,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--provider", default="heuristic")
    ap.add_argument("--model")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--workspace", type=Path)
    args = ap.parse_args()
    if not CORPUS.is_dir():
        sys.exit(f"{CORPUS} not found: run examples/section-377/fetch.py first")
    ws = args.workspace or HERE / ".work" / f"timeline-{args.provider}"
    (ws / "knowledge").mkdir(parents=True, exist_ok=True)
    out = HERE / "results" / f"timeline-{args.provider}.json"
    out.parent.mkdir(exist_ok=True)
    done = json.loads(out.read_text()) if out.exists() else {"provider": args.provider, "model": args.model, "stages": []}

    def log(msg: str) -> None:
        print(time.strftime("%H:%M:%S"), msg, flush=True)

    for i, stage in enumerate(STAGES):
        if i < len(done["stages"]):
            log(f"stage {i + 1} already built: {stage['name']}")
            continue
        log(f"stage {i + 1}: {stage['name']}")
        for item in stage["add"]:
            add(ws, item)
        (ws / "dakc.toml").write_text(config(args.provider, args.model, args.jobs, stage["past"]), encoding="utf-8")
        pages_before = done["stages"][-1]["after"]["pages"] if done["stages"] else 0
        rep = compile_with_retries(ws, log)
        record = {"stage": stage["name"], "added": stage["add"], "declared_past": [p for p, _ in stage["past"]],
                  "compile": summary(rep, pages_before), "after": snapshot(ws)}
        done["stages"].append(record)
        out.write_text(json.dumps(done, indent=2) + "\n", encoding="utf-8")
        c = record["compile"]
        log(f"  build {c['build']} {c['status']} in {c['seconds']} s: {c['passages_extracted']} passages extracted, "
            f"{c['claims_new']} claims new, {c['pages_written']} pages written, {c['pages_untouched']} untouched, "
            f"{c['usage'].get('llm_calls', 0)} model calls; {record['after']['pages_with_history']} pages with History")
    log(f"done: {out}")


if __name__ == "__main__":
    main()
