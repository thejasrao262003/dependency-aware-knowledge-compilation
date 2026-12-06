# Example: the Section 377 litigation, built as it unfolded

Section 377 of the Indian Penal Code (1860) criminalised "carnal intercourse against the
order of nature". Its constitutionality changed twice in nine years:

| Year | Court | Case | Outcome |
|---|---|---|---|
| 2009 | Delhi High Court | *Naz Foundation v. Govt. of NCT of Delhi* | read down for consenting adults |
| 2013 | Supreme Court | *Suresh Kumar Koushal v. Naz Foundation* | reversed: Section 377 upheld |
| 2018 | Supreme Court, five judges | *Navtej Singh Johar v. Union of India* | Koushal overruled |

This example turns the three judgments, five Wikipedia articles and nine pieces of
commentary (17 documents, 1.27 MB of text) into a DAKC knowledge base. It compiles them
**in the order the case unfolded**, one compile per stage. Each later judgment declares
the earlier ones past, so a fact that only an overturned judgment states moves to the
*History* section of its page instead of standing as current law.

## Run it

```bash
pip install dakc
python examples/section-377/fetch.py      # downloads the documents into .work/knowledge (cached)
python examples/section-377/timeline.py   # free: the heuristic provider, a few seconds
python examples/section-377/timeline.py --provider claude-code --model haiku --jobs 6   # about 2 hours
```

`fetch.py` downloads the judgments from Indian Kanoon, Wikipedia's plain text, and each
article, one request every few seconds. Nothing third-party is stored in this
repository. Each stage's report is written to `results/timeline-<provider>.json`: what
was extracted, what was rebuilt, what was left alone, model calls and time.

The stages:

1. **2009**: the Delhi High Court's judgment.
2. **2013**: Koushal is added. The 2009 judgment is declared past (`[[conflicts.scope]]`
   with `status = "past"`).
3. **2018**: Navtej Singh Johar is added. 2013 is declared past too.
4. **Commentary**: Wikipedia and the articles, all written after 2018.

## What it produced with Claude Haiku

Built on 5 December 2026 through Claude Code (`--model haiku`), 6 calls at a time.

| Stage | Passages extracted | Claims added | Pages written | Pages re-rendered | Pages untouched | Model calls | Time | Pages with History |
|---|---|---|---|---|---|---|---|---|
| 2009 Naz | 63 | 1,010 | 591 | 0 | 0 | 692 | 12 min | 0 |
| 2013 Koushal | 92 | 1,364 | 744 | 412 | 0 | 888 | 15 min | 587 |
| 2018 Navtej | 1,519 | 4,857 | 2,003 | 511 | 0 | 3,733 | 62 min | 1,153 |
| Commentary | 327 | 1,816 | 967 | 7 | 1,823 | 1,491 | 32 min | 1,153 |

In all: 9,047 claims from 2,438 passages, 3,514 entity pages, 6,804 model calls in two
hours. Stage 1 extracted 63 of the 2009 judgment's 244 passages; the other 181 came from
an earlier run's extraction cache (see [what the cache saved](#what-the-cache-saved)).

How to read it:

- **Declaring a judgment past is cheap.** In stage 2, 412 pages only moved claims of the
  2009 judgment into their History section: they were re-rendered, with no model call.
  587 pages had a History section after it.
- **Commentary touched a third of the wiki.** Stage 4 added nine articles and five
  encyclopedia entries; 1,823 of the 2,799 pages already built were not touched.
- **`dakc verify` passes on the result**: every claim's evidence lies inside its passage,
  every citation marker points to the page's own claims, conflict and link findings equal
  a detection from scratch, and the wiki files match the store.

### A page: Section 377 IPC

`wiki/pages/section377ipc.md` lists 232 facts, grouped by the documents that state them.
Its History section holds what only the 2009 and 2013 judgments said, with who said it:

```
## History

- According to NACO's affidavit, Section 377 IPC leaves gays and MSM vulnerable to police
  harassment. [^C236]
- According to Union of India, a second legislative purpose of Section 377 IPC is to serve
  the cause of public health by criminalising homosexual behaviour. [^C241]
```

`dakc trace page:section377ipc` shows the sentence each fact comes from, in which
document, under which heading.

### Who said it

A judgment is mostly reported speech: what a party argued, what another court held, what
a judge wrote in a separate opinion. The LLM extractor keeps the speaker ("The Attorney
General argued that ...", "Singhvi J. held that ...") and is given each passage's heading
path ("Navtej Singh Johar v. Union of India > Opinion of R.F. Nariman, J."), so it knows
whose opinion a passage is. On 20 passages of the three judgments, 76% of Claude Haiku's
claims named their speaker, against 60% without the heading path.

### Entity names

The extractor names one thing several ways. `dakc aliases` lists 94 groups of names that
likely mean the same thing, as lines to paste under `[aliases]`, for example:

```toml
"Section 377 of the Indian Penal Code" = "Section 377 IPC"
"Section 377 of the IPC" = "Section 377 IPC"
"Indian Constitution" = "Constitution of India"
"Article 21 of the Constitution of India" = "Article 21"
"IPC" = "Indian Penal Code"
```

Nothing is merged until the lines are added. Check them: a few groups are plausible but
wrong for a corpus of several statutes ("Section 3" and "Section 3 of the Medical
Termination of Pregnancy Act, 1971").

## The hearing desk

`dakc serve -w examples/section-377/.work/timeline-claude-code`, then open
`http://127.0.0.1:8765/legal/`. It shows the three judgments as a matter file, a table of
every authority they cite and how each treats it, a search over the verbatim sentences
with paragraph pinpoints, the submissions against the findings, and a brief builder.

With the `claude-code` provider, the desk has the model read each statement's kind,
speaker and treatment of cases. That is 539 Haiku calls for 6,363 statements, made once in
the background after `dakc serve` starts and then cached. `dakc legal --dry-run` counts
them; `[legal] heuristics = "rules"` in `dakc.toml` keeps the free wording rules instead.

## What the cache saved

Extractions are cached by the passage's text, its heading and the extractor. This build
started from the cache of an earlier run that used the same prompt but split sentences
differently (before abbreviations such as "v." and "No." were recognised). 181 of the
2009 judgment's 244 passages came from that cache; the 63 whose sentences were now split
differently were extracted again, so their claims cite the right sentences.

## With the free heuristic provider

The same four stages with `provider = "heuristic"` (no model) take 10 seconds in all and
produce 4,963 claims. They are rougher: the heuristic keeps sentences as claims and names
entities by their capitalised words. Use it to see how the stages rebuild, not for the
content.
