"""Legal views over a knowledge base of court judgments: the hearing desk at ``/legal``.

Read-only and computed from the store, for a practitioner preparing a hearing:

- **Judgments**: documents whose title reads ``A v. B (Court, date)``. Their bench and author
  come from the header lines, their opinions from headings ``Opinion of ...``, and their
  status from the ``[[conflicts.scope]]`` rules (``status = "past"`` with a ``label``
  saying by what they were reversed or overruled).
- **Cases**: the names the extractor gave cited cases ("Koushal", "Suresh Kumar Koushal v.
  Naz Foundation", "Suresh Koushal's case") grouped into one case each.
- **Treatment**: how a statement treats a case (overruled, reversed, doubted, distinguished,
  relied on, referred to), read from its wording.
- **Kind**: whether a statement is a holding, an observation, a submission or a plain
  statement, read from its first reporting verb ("X argued that", "The Court held that").
- **Provisions**: Articles and Sections a statement names, with the statute.
- **Pinpoints**: the paragraph a quoted sentence is in, from the court's own numbering in
  the source text.

Treatment, kind, jurisdiction and year are inferred and are labelled so in the API. Kind,
speaker and treatment are read by the wording rules here, or by the workspace's model when
``[legal] heuristics`` says so (:mod:`dakc.legal_readings`); each statement says which
(``read_by``). What a practitioner copies is always the verbatim source sentence.
"""

from __future__ import annotations

import bisect
import json
import math
import re
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

from dakc.conflicts import rule_status
from dakc.hashing import entity_key
from dakc.parsing import split_sentences

# ---------------------------------------------------------------- statement kinds

_COURT_WORDS = re.compile(r"\b(court|bench|justice|judges?|j\.|jj\.|cji|c\.j\.|majority|minority|dissent|opinion|"
                          r"judgment|judgement|lordships?|we|tribunal|house of lords|privy council)\b|\bJ$", re.I)
_PARTY_WORDS = re.compile(r"\b(petitioners?|respondents?|appellants?|applicants?|counsel|advocates?|solicitor|"
                          r"attorney|a\.?s\.?g\.?|intervenors?|interveners?|amicus|learned|shri|smt|mr|ms|mrs|"
                          r"union of india|government|state|plaintiffs?|defendants?|accused|complainant)\b", re.I)
_THAT = r"(?=\s*(?:,\s*|\s+(?:also|further|rightly|correctly|specifically|categorically|clearly)\s+)?(?:\s+that\b|:|\s*\"|\s*“))"
_SUBMIT = r"argu(?:ed|es)|submit(?:ted|s)|contend(?:ed|s)|urg(?:ed|es)|plead(?:ed|s)|canvass(?:ed|es)|assert(?:ed|s)|" \
          r"claim(?:ed|s)|maintain(?:ed|s)|aver(?:red|s)|pray(?:ed|s)|countered|responded|highlighted|stressed"
_HOLD = r"h[eo]lds?|declar(?:ed|es)|rul(?:ed|es)|conclud(?:ed|es)|decid(?:ed|es)|answer(?:ed|s)|direct(?:ed|s)|" \
        r"f(?:ou|i)nds?|f(?:ou|i)nd"
_OBSERVE = r"stat(?:ed|es)|observ(?:ed|es)|not(?:ed|es)|opin(?:ed|es)|wr(?:o|i)tes?|remark(?:ed|s)|emphasi[sz](?:ed|es)|" \
           r"explain(?:ed|s)|reason(?:ed|s)|recogni[sz](?:ed|es)|record(?:ed|s)|sa(?:id|ys)|point(?:ed|s) out|" \
           r"add(?:ed|s)|clarifi(?:ed|es)|accept(?:ed|s)|reject(?:ed|s)|affirm(?:ed|s)|acknowledg(?:ed|es)"
_ACT = r"overrul(?:ed|es)|upheld|uphold(?:s)?|struck down|strikes down|read down|reads down|set aside|sets aside|" \
       r"revers(?:ed|es)|decriminali[sz](?:ed|es)|invalidat(?:ed|es)"
_REPORTING = re.compile(
    rf"\b(?:(?P<submission>{_SUBMIT}){_THAT}|(?P<relied>rel(?:ied|ies) (?:up)?on)\b|(?P<holding>{_HOLD}){_THAT}|"
    rf"(?P<act>{_ACT})\b|(?P<observation>{_OBSERVE}){_THAT})", re.I)
_STRONG_SUBMIT = re.compile(r"submit|contend|urg|plead|canvass|pray|aver|counter|respond", re.I)
_ACCORDING = re.compile(r"^(?:According to|As per|In the (?:view|opinion) of)\s+(?P<who>[^,]{2,90}),", re.I)
_LEAD = re.compile(r"^(?:however|further|thus|therefore|hence|moreover|accordingly|in addition|also|finally|similarly),?\s+", re.I)
_QUOTED = re.compile(r"^(?:A|The) (?:quoted|cited) (?:passage|text|extract)|\bquot(?:ed|es|ing)\b", re.I)

KINDS = ("holding", "observation", "submission", "view", "statement")


@dataclass(frozen=True)
class Reading:
    """How a statement reads: its kind, who it attributes the view to, and where the verb is."""

    kind: str  # holding | observation | submission | statement
    speaker: str = ""
    verb_at: int = -1
    verb_end: int = -1


def read_statement(text: str) -> Reading:
    """The kind of a statement and its speaker, from its first reporting verb.

    "Indu Malhotra J. held that ..." is a holding of Indu Malhotra J.; "The ASG submitted that
    ..." a submission; "The Delhi High Court stated that ..." an observation (a court's own
    reasoning); "Section 377 was enacted in 1860." a plain statement. A party's observation
    ("The petitioners highlighted that ...") is a submission; a court's "relied on" is an
    observation and a party's a submission. Inferred from wording."""
    m = _ACCORDING.match(text)
    if m:
        who = m.group("who").strip()
        kind = "observation" if _COURT_WORDS.search(who) else "submission" if _PARTY_WORDS.search(who) else "view"
        return Reading(kind, who, m.start(), m.end())
    m = _REPORTING.search(text)
    if not m:
        return Reading("statement")
    speaker = _LEAD.sub("", text[:m.start()].strip().rstrip(","))
    speaker = re.sub(r"\s+(?:has|had|have|also|further|then|rightly|correctly|specifically|categorically|was|were|is|are)$",
                     "", speaker, flags=re.I).strip()
    court, party = bool(_COURT_WORDS.search(speaker)), bool(_PARTY_WORDS.search(speaker))
    impersonal = re.match(r"^(?:it|this|that)$", speaker, re.I) is not None
    group = m.lastgroup or "observation"
    if group == "act":
        kind = "holding" if (court or not party) else "submission"
    elif group == "relied":
        kind = "submission" if party and not court else "observation"
    elif group == "submission":
        if court and not party:
            kind = "observation"
        elif party or impersonal or _STRONG_SUBMIT.match(m.group("submission")):
            kind = "submission"  # "Trust God Ministries submitted": a party's submission, by the verb
        else:
            kind = "view"  # "Bentham argued that": a view the text reports
    elif group == "holding":
        kind = "submission" if party and not court else "holding"
    else:
        kind = "submission" if party and not court else "observation"
    if impersonal:
        speaker = ""
    if len(speaker) > 90 or not speaker and not impersonal and m.start() > 0:
        speaker = speaker[:90]
    return Reading(kind, speaker, m.start(), m.end())


# ---------------------------------------------------------------- treatment of cases

TREATMENTS = ("overruled", "reversed", "doubted", "distinguished", "relied on", "referred to")
_TREAT = [
    ("overruled", re.compile(r"\boverrul(?:ed|es|ing)\b", re.I)),
    ("reversed", re.compile(r"\brevers(?:ed|es|ing)\b|\bset(?:s|ting)? aside\b", re.I)),
    ("doubted", re.compile(r"\bwrongly decided\b|\bnot (?:good|correct) law\b|\bno longer good law\b|\bper incuriam\b|"
                           r"\bdoubted\b|\berroneous(?:ly)?\b|\bbad law\b|\bcannot be sustained\b", re.I)),
    ("distinguished", re.compile(r"\bdistinguish(?:ed|es|ing)\b(?! (?:experts?|scholars?|jurists?))|\b(?:not|in)applicable\b", re.I)),
    ("relied on", re.compile(r"\brel(?:ied|ies|y|ying) (?:up)?on\b|\bfollow(?:ed|s|ing)\b|\bappl(?:ied|ies|ying)\b|"
                             r"\badopt(?:ed|s|ing)\b|\bapprov(?:ed|es|ing)\b|\baffirm(?:ed|s|ing)\b|\bendors(?:ed|es|ing)\b|"
                             r"\breiterat(?:ed|es|ing)\b|\bdrew (?:up)?on\b|\bdraws (?:up)?on\b", re.I)),
]
_OWN_COURT = re.compile(r"\b(?:this court|we|our|us|the bench|constitution bench|the present bench)\b", re.I)
_PASSIVE = re.compile(r"\b(?:was|were|is|are|been|be|being|stands?)\s+(?:\w+ly\s+)?$", re.I)
ADVERSE = {"overruled", "reversed", "doubted"}


def treatment_of(text: str) -> tuple[str, int, int] | None:
    """The strongest treatment verb in a statement, with its span, or None."""
    best = None
    for rank, (name, rx) in enumerate(_TREAT):
        m = rx.search(text)
        if m and (best is None or rank < best[0]):
            best = (rank, name, m.start(), m.end())
    return None if best is None else (best[1], best[2], best[3])


# ---------------------------------------------------------------- case names

_CASE_SPLIT = re.compile(r"\s+(?:v\.?|vs\.?|versus)(?:\s+|$)", re.I)
_PARTY_STOP = {
    "the", "of", "and", "anr", "ors", "others", "another", "et", "al", "union", "india", "govt", "government", "thr",
    "through", "secretary", "ministry", "mr", "ms", "mrs", "shri", "smt", "sri", "justice", "retd", "dr", "re", "ex",
    "parte", "ltd", "limited", "inc", "co", "corp", "for", "in", "on", "nct", "uoi", "state", "a", "an", "&",
}
_CASE_SUFFIX = re.compile(r"(?:'s|’s)?\s+(?:case|judgment|judgement|decision|verdict|ruling|view|court|bench|opinion)$", re.I)


def is_case_name(name: str) -> bool:
    return _CASE_SPLIT.search(" " + name.strip() + " ") is not None and len(name) < 160


def _party_tokens(party: str) -> frozenset[str]:
    return frozenset(t for t in re.findall(r"[a-z]{2,}", party.lower()) if t not in _PARTY_STOP)


def _parties(name: str) -> tuple[str, str]:
    parts = _CASE_SPLIT.split(" " + name.strip() + " ", maxsplit=1)
    a = parts[0].strip()
    b = parts[1].strip() if len(parts) > 1 else ""
    return a, b


def _close(a: str, b: str) -> bool:
    if a == b:
        return True
    if min(len(a), len(b)) < 6 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    short, long_ = sorted((a, b), key=len)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def _subset(small: frozenset[str], big: frozenset[str]) -> bool:
    return bool(small) and all(any(_close(t, u) for u in big) for t in small)


def _same_case(x: str, y: str) -> bool:
    """Whether two case names name the same case: one first party's words are among the
    other's ("Koushal" and "Suresh Kumar Koushal"), and the second parties share a word, read
    the same, or one is missing ("Bowers v.")."""
    (a1, b1), (a2, b2) = _parties(x), _parties(y)
    t1, t2 = _party_tokens(a1), _party_tokens(a2)
    if not (_subset(t1, t2) or _subset(t2, t1)):
        return False
    s1, s2 = _party_tokens(b1), _party_tokens(b2)
    if not b1 or not b2:
        return True
    if s1 and s2:
        return bool(s1 & s2) or _subset(s1, s2) or _subset(s2, s1)
    return not s1 and not s2  # both generic ("Union of India", "State")


def _acronym_of(token: str, words: list[str]) -> bool:
    """Whether ``token`` ("NALSA") is built from prefixes of ``words`` in order
    (NAtional Legal Services Authority)."""
    tok, ws = token.lower(), [w.lower() for w in words]

    def go(i: int, j: int) -> bool:
        if i == len(tok):
            return j == len(ws)
        if j == len(ws):
            return False
        return any(tok[i:i + k] == ws[j][:k] and go(i + k, j + 1) for k in range(1, min(len(ws[j]), len(tok) - i) + 1))
    return 2 <= len(ws) <= 8 and go(0, 0)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "case"


@dataclass
class Case:
    id: str
    name: str
    names: list[str]
    claims: int = 0
    year: int | None = None
    jurisdiction: str = "Other"
    doc: str | None = None  # source id when the case is a judgment in the knowledge base
    short: list[str] = field(default_factory=list)  # bare words that name it in text ("Koushal")


def cluster_cases(names: dict[str, int]) -> tuple[dict[str, Case], dict[str, str]]:
    """Group case names into cases. Returns (cases by id, case id by entity name), short
    forms ("Koushal", "NALSA case", "Suresh Koushal's case") included when they name
    exactly one case."""
    full = sorted((n for n in names if is_case_name(n)), key=lambda n: (-names[n], n))
    parent = list(range(len(full)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    by_token: dict[str, list[int]] = defaultdict(list)
    for i, n in enumerate(full):
        for t in _party_tokens(_parties(n)[0]):
            by_token[t].append(i)
    for i, n in enumerate(full):
        cand = {j for t in _party_tokens(_parties(n)[0]) for j in by_token[t] if j > i}
        cand |= {j for t in _party_tokens(_parties(n)[0]) for u, js in by_token.items() if u != t and _close(t, u) for j in js if j > i}
        for j in cand:
            if _same_case(n, full[j]):
                parent[find(j)] = find(i)
    groups: dict[int, list[str]] = defaultdict(list)
    for i, n in enumerate(full):
        groups[find(i)].append(n)
    cases: dict[str, Case] = {}
    of_name: dict[str, str] = {}
    for members in groups.values():
        members.sort(key=lambda n: (-names[n], len(n)))
        canon = next((n for n in members if _parties(n)[1]), members[0])
        cid = _slug(canon)
        while cid in cases:
            cid += "-"
        first = _parties(canon)[0]
        words = [w for w in re.findall(r"[A-Za-z]{2,}", first) if w.lower() not in _PARTY_STOP]
        cases[cid] = Case(cid, canon, members, sum(names[n] for n in members))
        for n in members:
            of_name[n] = cid
        cases[cid]._words = words  # type: ignore[attr-defined]
    # Short forms: one word ("Koushal", "NALSA") or a name with a case suffix ("Naz case").
    for n in names:
        if n in of_name:
            continue
        stem, suffixed = n.strip(), False
        while True:
            s2 = _CASE_SUFFIX.sub("", stem)
            if s2 == stem:
                break
            stem, suffixed = s2.strip(), True
        toks = _party_tokens(stem)
        if not toks or not (suffixed or len(stem.split()) == 1) or len(stem.split()) > 4:
            continue
        if not stem[:1].isupper():
            continue
        one = len(stem.split()) == 1
        hits = [c for c in cases.values()
                if (_subset(toks, _party_tokens(_parties(c.name)[0]))
                    and (not one or (len(c._words) <= 3 and stem.lower() in (c._words[0].lower(), c._words[-1].lower()))))  # type: ignore[attr-defined]
                or (len(stem.split()) == 1 and stem.isupper() and len(stem) >= 4 and len(c._words) >= 3  # type: ignore[attr-defined]
                    and _acronym_of(stem, c._words))]  # type: ignore[attr-defined]
        if len(hits) == 1:
            of_name[n] = hits[0].id
            hits[0].names.append(n)
            hits[0].claims += names[n]
            if len(stem.split()) == 1:
                hits[0].short = sorted(set(hits[0].short) | {stem})
    return cases, of_name


# ---------------------------------------------------------------- provisions

_PROV = re.compile(
    r"\b(Articles?|Sections?|Art\.|Arts\.|Sec\.|Secs\.|Ss\.)\s+"
    r"(\d{1,4}[A-Z]?(?:\(\w{1,5}\))*(?:\s*(?:,|and|&|or|to)\s*\d{1,4}[A-Z]?(?:\(\w{1,5}\))*)*)", re.I)
_STATUTE = re.compile(
    r"^\s*(?:of\s+(?:the\s+)?)?(?P<s>IPC|I\.P\.C\.?|CrPC|Cr\.P\.C\.?|"
    r"(?:Indian\s+)?Penal\s+Code(?:,?\s*1860)?|Code\s+of\s+Criminal\s+Procedure(?:,?\s*\d{4})?|"
    r"(?:Indian\s+)?Constitution(?:\s+of\s+India)?|European\s+Convention(?:\s+on\s+Human\s+Rights)?|ECHR|ICCPR|"
    r"(?:[A-Z][\w.'()-]*\s+){1,7}(?:Act|Code|Rules|Regulations?)(?:,?\s*\d{4})?)", re.I)


def _statute_name(s: str) -> str:
    low = s.lower()
    if re.search(r"\bi\.?p\.?c\b|penal code", low):
        return "IPC"
    if re.search(r"crpc|cr\.p\.c|criminal procedure", low):
        return "CrPC"
    if "constitution" in low:
        return "Constitution"
    if "european convention" in low or low == "echr":
        return "ECHR"
    if low == "iccpr":
        return "ICCPR"
    return re.sub(r"\s+", " ", s).strip(" ,")


def provisions_in(text: str) -> list[tuple[str, str, str]]:
    """(kind, number, statute) for each Article or Section named in ``text``: "Articles 14,
    15 and 21 of the Constitution" gives three. The statute is "" when the text names none."""
    out = []
    for m in _PROV.finditer(text):
        kind = "Article" if m.group(1).lower().startswith("art") else "Section"
        sm = _STATUTE.match(text[m.end():m.end() + 80])
        statute = _statute_name(sm.group("s")) if sm else ""
        if not statute and re.match(r"^\s*(?:of\s+the\s+)?(?:Act|Code|Bill)\b", text[m.end():]):
            continue  # "Section 3 of the Act": an unnamed statute
        for num in re.findall(r"(\d{1,4}[A-Z]?)(?:\(\w{1,5}\))*", m.group(2)):
            out.append((kind, num, statute))
    return out


# ---------------------------------------------------------------- jurisdiction

_JURIS = [
    ("India", re.compile(r"\bSCC\b|\bAIR\b|\bSCR\b|\bCri\.? ?L\.? ?J\b|\bHigh Court\b|Supreme Court of India|Union of India|"
                         r"\bState of (?:U\.?P|Madras|Maharashtra|Bihar|Punjab|Kerala|Rajasthan|West Bengal|Gujarat|"
                         r"Tamil Nadu|Bombay|Haryana|M\.?P|Karnataka|Orissa|Andhra|Delhi|Uttar Pradesh|Madhya Pradesh)|"
                         r"\bEmperor\b|\bQueen Empress\b|Delhi Administration|Govt\. of NCT", re.I)),
    ("United States", re.compile(r"\bU\.\s?S\.|United States|\bAmerican\b|\bS\.\s?Ct\.|\bL\.\s?Ed|\bF\.\s?\dd\b|"
                                 r"\bv\.?\s+(?:Texas|Georgia|Hodges|Evans|Hardwick|Casey|Wade|Board of Education|"
                                 r"Louisiana|Connecticut|Virginia|Barnette)\b|Justice (?:Kennedy|Scalia|O'Connor|"
                                 r"Ginsburg|Sotomayor|Brennan|Blackmun|Stevens|Douglas|Harlan)", re.I)),
    ("United Kingdom", re.compile(r"House of Lords|\bEngland\b|\bEnglish\b|United Kingdom(?!,)|\bUKHL\b|\bUKSC\b|\bWLR\b|"
                                  r"\bAll ER\b|Privy Council|Court of Appeal|\bQ\.?B\.?D?\b|Secretary of State", re.I)),
    ("Europe (ECtHR)", re.compile(r"European Court|\bECHR\b|\bEHRR\b|Strasbourg|European Convention|"
                                  r"v\.?\s+(?:United Kingdom|Ireland|Cyprus|Germany|Italy|Austria|France|Russia|"
                                  r"Republic of Ireland|UK|the United Kingdom)\b", re.I)),
    ("Canada", re.compile(r"\bCanad|\bS\.C\.R\.\s*\d|\bAlberta\b|\bOntario\b|Supreme Court of Canada", re.I)),
    ("South Africa", re.compile(r"South Africa|\bZACC\b|Minister of (?:Justice|Home Affairs)|Constitutional Court", re.I)),
]
JURISDICTIONS = [j for j, _ in _JURIS] + ["Other"]


_ELSEWHERE = re.compile(r"Hong Kong|\bHKC?FA\b|Kenya|Botswana|Belize|Fiji|Philippine|Trinidad|Nepal|Pakistan|Bangladesh|"
                        r"Sri Lanka|Singapore|Malaysia|Australia|New Zealand|Ireland(?! v)|Caribbean|Commission of Elections|"
                        r"Human Rights Committee|United Nations", re.I)


def jurisdiction_of(texts: list[str]) -> str:
    if any(_ELSEWHERE.search(t) for t in texts[:2]) or sum(bool(_ELSEWHERE.search(t)) for t in texts) >= 2:
        return "Other"  # another jurisdiction, though its court is also a "High Court"
    score: Counter[str] = Counter()
    for t in texts:
        for name, rx in _JURIS:
            score[name] += len(rx.findall(t))
    if not score or score.most_common(1)[0][1] == 0:
        return "Other"
    return score.most_common(1)[0][0]


_YEAR = re.compile(r"(?<!\d)(1[6-9]\d\d|20[0-4]\d)(?!\d)")


# ---------------------------------------------------------------- documents

_JUDGMENT_TITLE = re.compile(r"^(?P<name>.+?\s(?:v\.?|vs\.?|versus)\s.+?)\s*\((?P<court>[^,()]+),\s*(?P<date>[^()]+?)\)\s*$", re.I)
_DATE = re.compile(r"(\d{1,2})\s+([A-Za-z]+),?\s+(\d{4})")
_MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                        "september", "october", "november", "december"], 1)}
_CASE_NO = re.compile(r"\b((?:WP|W\.P\.)\s*\((?:C|Crl?|Civil|Criminal)\)\s*No\.?\s*[\d/]+(?:\s*of\s*\d{4})?|"
                      r"(?:CIVIL|CRIMINAL)\s+APPEAL\s+NO\.?\s*[\d/]+\s*OF\s*\d{4}|"
                      r"WRIT\s+PETITION\s*\((?:CIVIL|CRIMINAL)\)\s*NO\.?\s*\d+\s*OF\s*\d{4}|"
                      r"SLP\s*\((?:C|Crl)\)\s*No\.?\s*[\d/]+\s*of\s*\d{4})", re.I)


def _iso(date: str) -> tuple[str, int | None]:
    m = _DATE.search(date)
    if m and m.group(2).lower() in _MONTHS:
        return f"{m.group(3)}-{_MONTHS[m.group(2).lower()]:02d}-{int(m.group(1)):02d}", int(m.group(3))
    y = _YEAR.search(date)
    return "", int(y.group(1)) if y else None


@dataclass
class Doc:
    id: str
    path: str
    title: str
    url: str = ""
    group: str = ""
    status: str = "current"
    status_label: str = ""
    judgment: dict[str, Any] | None = None
    case: str | None = None  # case id when a judgment

    @property
    def site(self) -> str:
        return urlparse(self.url).netloc.removeprefix("www.") if self.url else ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "path": self.path, "title": self.title, "url": self.url, "site": self.site,
                "group": self.group, "status": self.status, "status_label": self.status_label,
                "judgment": self.judgment, "case": self.case}


def parse_judgment(title: str, text: str) -> dict[str, Any] | None:
    """Court, date, bench, author and case numbers of a judgment, from its title line
    ("A v. B (Court, 2 July 2009)") and its header lines ("Bench: ...", "Author: ...")."""
    m = _JUDGMENT_TITLE.match(title)
    if not m:
        return None
    iso, year = _iso(m.group("date"))
    head = text[:6000]
    bench = re.search(r"(?m)^\s*Bench:\s*(.+)$", head)
    author = re.search(r"(?m)^\s*Author:\s*(.+)$", head)
    numbers = list(dict.fromkeys(re.sub(r"\s+", " ", n).strip() for n in _CASE_NO.findall(head)))[:3]
    return {"name": m.group("name").strip(), "court": m.group("court").strip(), "date": m.group("date").strip(),
            "iso": iso, "year": year, "bench": [b.strip() for b in bench.group(1).split(",")] if bench else [],
            "author": author.group(1).strip() if author else "", "numbers": numbers}


# ---------------------------------------------------------------- paragraph pinpoints

_MD = re.compile(r"[*_`>#]+")
_PARA_LINE = re.compile(r"^\s*(?:>\s*)?(\d{1,3})\.\s+\S")


class Pinpoints:
    """Finds the paragraph a sentence is in, from the court's own numbering ("16. The
    petitioners ...") at line starts. Numbering restarts at each ``## `` section (an opinion),
    and only numbers that follow on from the last one (n+1 to n+3) count, so a numbered list
    quoted from another judgment does not move the count."""

    def __init__(self, text: str):
        parts: list[str] = []
        self.starts: list[int] = []
        self.paras: list[int | None] = []
        pos, para = 0, None
        for line in text.splitlines():
            if line.startswith("## "):
                para = None
            m = _PARA_LINE.match(line)
            if m:
                n = int(m.group(1))
                if (para is None and n <= 3) or (para is not None and para < n <= para + 3):
                    para = n
            norm = " ".join(_MD.sub(" ", line).split())
            if not norm:
                continue
            self.starts.append(pos)
            self.paras.append(para)
            parts.append(norm)
            pos += len(norm) + 1
        self.text = " ".join(parts)

    def para_of(self, sentence: str, hint: int = 0) -> tuple[int | None, int]:
        s = " ".join(_MD.sub(" ", sentence).split())
        if len(s) < 12:
            return None, hint
        for probe in (s[:60], s[len(s) // 3:len(s) // 3 + 40], s[-40:]):
            at = self.text.find(probe, hint)
            if at < 0:
                at = self.text.find(probe)
            if at >= 0:
                i = bisect.bisect_right(self.starts, at) - 1
                return (self.paras[i] if i >= 0 else None), at
        return None, hint


_JUNK = re.compile(r"[\ue000-\uf8ff\ufffd\u2022\u25aa\u25cf\uf0b7]")


def _clean(quote: str) -> str:
    """A quotation without the bullet and private-use glyphs PDF and HTML extraction leave."""
    return re.sub(r"\s{2,}", " ", _JUNK.sub(" ", quote)).strip()


def _judge_name(name: str) -> str:
    """ "G.S. SINGHVI, J." -> "G.S. Singhvi, J." (all-capital words of four letters or more
    are title-cased; "CJI", "J." and initials are kept)."""
    return re.sub(r"\b[A-Z]{4,}\b", lambda m: m.group(0).capitalize(), name)


# ---------------------------------------------------------------- the index

_WORD = re.compile(r"[a-z0-9]+(?:\([a-z0-9]+\))*")
_STOP = set("a an and are as at be been by for from has have he her his in is it its of on or that the their this "
            "to was were which who will with not no its into than then there these those also such any all".split())


def _terms(text: str) -> list[str]:
    out = []
    for t in _WORD.findall(text.lower()):
        if t in _STOP:
            continue
        if len(t) > 4 and t.endswith("ies"):
            t = t[:-3] + "y"
        elif len(t) > 3 and t.endswith("s") and not t.endswith(("ss", "us", "is")):
            t = t[:-1]
        out.append(t)
    return out


@dataclass
class Statement:
    id: str  # claim id @ passage id
    claim: str
    passage: str
    doc: str
    text: str
    quote: str
    sentences: list[int]
    heading: str
    opinion: str
    kind: str
    speaker: str
    para: int | None
    cases: list[str]
    provisions: list[str]
    cited_holding: str | None = None  # case id whose holding this reports, when not the document's own
    readings: list[str] = field(default_factory=list)  # the claims DAKC read from this sentence
    read_by: str = "wording"  # "model" when kind, speaker and treatments are the model's (dakc.legal_readings)
    treatments: list[tuple[str, str, str | None]] = field(default_factory=list)  # model: (case, treatment, by)

    def card(self, ix: LegalIndex) -> dict[str, Any]:
        d = ix.docs[self.doc]
        status, label = d.status, d.status_label
        if self.cited_holding and self.cited_holding in ix.adverse:
            status, label = "past", ix.adverse[self.cited_holding]
        cited = ix.cases[self.cited_holding].name if self.cited_holding in ix.cases else ("another court" if self.cited_holding else "")
        return {
            "id": self.id, "claim": self.claim, "passage": self.passage, "doc": self.doc, "text": self.text,
            "readings": list(dict.fromkeys([self.text, *self.readings])),
            "quote": ("… " + self.quote) if self.quote[:1].islower() else self.quote, "sentences": self.sentences, "opinion": self.opinion, "kind": self.kind,
            "speaker": self.speaker, "para": self.para, "cases": self.cases, "provisions": self.provisions,
            "cited_holding": self.cited_holding, "cited_name": cited, "status": status, "status_label": label,
            "citation": ix.citation(self), "judgment": d.judgment is not None, "doc_title": d.title,
            "read_by": self.read_by,
        }


@dataclass
class Edge:
    src: str  # case id that treats
    dst: str  # case id treated
    treatment: str
    statement: str
    doc: str  # where it is recorded
    opinion: str
    declared: bool = False  # from a [[conflicts.scope]] label, not from wording


class LegalIndex:
    """Everything the hearing desk shows, computed once per build (see :func:`index_for`)."""

    def __init__(self, kb: Any, readings: dict[str, dict[str, Any]] | None = None, readings_fp: str = ""):
        """``readings``: the model's readings by statement key (see :mod:`dakc.legal_readings`),
        made under ``readings_fp``; statements without one are read by wording."""
        store = kb.store
        self.readings_fp = readings_fp
        self.readings_count = 0
        rules = kb.workspace.config.conflict_rules
        self.head = store.head
        conn = store.conn
        # Documents.
        self.docs: dict[str, Doc] = {}
        texts: dict[str, str] = {}
        for sid, path in conn.execute("SELECT id, path FROM sources WHERE to_build IS NULL ORDER BY path"):
            try:
                text = kb.read(sid).text
            except Exception:  # noqa: BLE001 - a missing file still lists the document
                text = ""
            texts[sid] = text
            first = next((ln[2:].strip() for ln in text.splitlines() if ln.startswith("# ")), "")
            title = first or PurePosixPath(path).stem.replace("-", " ")
            url = re.search(r"_Source:\s*(\S+?)[\s_]", text[:2000])
            label = ""
            for r in rules:
                if r.status and r.applies(path):
                    label = r.label_for(path) or label
            self.docs[sid] = Doc(sid, path, title, url.group(1) if url else "",
                                 PurePosixPath(path).parts[0] if len(PurePosixPath(path).parts) > 1 else "",
                                 rule_status(path, rules) or "current", label, parse_judgment(first, text))
        # Passages.
        self.passages: dict[str, dict[str, Any]] = {}
        for pid, payload in conn.execute("SELECT id, payload FROM artifacts WHERE kind='passage' AND to_build IS NULL"):
            p = json.loads(payload)
            self.passages[pid] = {"doc": p["source_id"], "heading": p.get("heading", ""), "text": p["text"],
                                  "occurrence": p.get("occurrence", 0)}
        # Cases.
        names: dict[str, int] = {}
        for (payload,) in conn.execute("SELECT payload FROM artifacts WHERE kind='entity' AND to_build IS NULL"):
            e = json.loads(payload)
            names[e["name"]] = names.get(e["name"], 0) + len(e.get("claim_ids", ()))
        for d in self.docs.values():
            if d.judgment:
                names.setdefault(d.judgment["name"], 0)
        self.cases, self.case_of_name = cluster_cases(names)
        self.case_of_key = {entity_key(n): c for n, c in self.case_of_name.items()}
        for d in self.docs.values():
            if d.judgment:
                cid = self.case_of_name.get(d.judgment["name"])
                if cid:
                    d.case = cid
                    c = self.cases[cid]
                    c.doc, c.year, c.jurisdiction = d.id, d.judgment["year"], "India" if "india" in d.judgment["court"].lower() \
                        or "high court" in d.judgment["court"].lower() or "supreme court" == d.judgment["court"].lower() else c.jurisdiction
        self.judgments = sorted((d for d in self.docs.values() if d.judgment),
                                key=lambda d: (d.judgment["iso"] or str(d.judgment["year"] or 0), d.path))  # type: ignore[index]
        self._with_opinions = {p["doc"] for p in self.passages.values() if "> opinion of " in p["heading"].lower()}
        # Statements.
        pins = {sid: Pinpoints(t) for sid, t in texts.items() if self.docs[sid].judgment}
        hints: dict[str, int] = defaultdict(int)
        sents_cache: dict[str, list[str]] = {}
        self.statements: dict[str, Statement] = {}
        mention_texts: dict[str, list[str]] = defaultdict(list)
        rows = conn.execute("SELECT id, payload FROM artifacts WHERE kind='claim' AND to_build IS NULL").fetchall()
        order = {pid: (p["doc"], p["occurrence"]) for pid, p in self.passages.items()}
        flat = [(cid, s) for cid, payload in rows for s in json.loads(payload)["supports"] if s[0] in self.passages]
        flat.sort(key=lambda x: (order[x[1][0]], min(x[1][3]) if x[1][3] else 0))
        for cid, (pid, text, ents, ev) in flat:
            p = self.passages[pid]
            doc = self.docs.get(p["doc"])
            if doc is None:
                continue
            sents = sents_cache.get(pid)
            if sents is None:
                sents = sents_cache[pid] = split_sentences(p["text"])
            quote = _clean(" ".join(sents[i] for i in ev if 0 <= i < len(sents)))
            para = None
            if p["doc"] in pins and quote:
                para, hints[p["doc"]] = pins[p["doc"]].para_of(quote, hints[p["doc"]])
            opinion = self._opinion(p["heading"], doc)
            reading = read_statement(text)
            if reading.speaker and doc.judgment:
                bench = self._is_bench(reading.speaker, doc)
                if reading.kind == "submission" and bench:
                    reading = Reading("observation", reading.speaker, reading.verb_at, reading.verb_end)
                elif reading.kind in ("holding", "observation") and not bench and not _COURT_WORDS.search(reading.speaker):
                    # "H.L.A. Hart held that", "The Law Commission observed that": a view the
                    # judgment cites, not the Court's own reasoning.
                    reading = Reading("view", reading.speaker, reading.verb_at, reading.verb_end)
            cases = list(dict.fromkeys(c for c in (self.case_of_key.get(entity_key(n)) for n in ents) if c))
            provs = list(dict.fromkeys(f"{k} {n}" + (f" · {s}" if s else "") for k, n, s in provisions_in(text)))
            st = Statement(f"{cid}@{pid}", cid, pid, p["doc"], text, quote, list(ev), p["heading"], opinion, reading.kind,
                           reading.speaker, para, cases, provs)
            if reading.kind in ("holding", "observation") and doc.judgment:
                st.cited_holding = self._cited(text, reading, cases, doc)
                if st.cited_holding is None and reading.speaker and not self._own_court(reading.speaker, doc):
                    st.cited_holding = "*"  # another court, not named as a case
            self.statements[st.id] = st
            for c in cases:
                mention_texts[c].append(quote or text)
        self._merge_same_sentence()
        if readings_fp:
            self._apply_readings(readings or {})
        self._resolve_statutes()
        # Years and jurisdictions of cited cases (inferred from the sentences that cite them).
        for c in self.cases.values():
            if c.doc:
                continue
            years: Counter[int] = Counter()
            for n in c.names:
                for y in _YEAR.findall(n):
                    years[int(y)] += 5
            for t in mention_texts.get(c.id, [])[:40]:
                for n in [*c.names, *c.short]:
                    at = t.find(n)
                    if at >= 0:
                        for y in _YEAR.findall(t[at + len(n):at + len(n) + 70])[:1]:
                            years[int(y)] += 1
                        break
            c.year = years.most_common(1)[0][0] if years else None
            # The case's names and the citation right after each mention ("319 U.S. 624"), not
            # the whole sentence: every sentence of an Indian judgment reads as Indian.
            windows = []
            for t in mention_texts.get(c.id, [])[:40]:
                for n in sorted([*c.names, *c.short], key=len, reverse=True):
                    at = t.find(n)
                    if at >= 0:
                        windows.append(t[max(0, at - 40):at + len(n) + 90])
                        break
            c.jurisdiction = jurisdiction_of([*c.names, *c.names, *windows])
        # Treatment edges.
        self.edges: list[Edge] = []
        self.noted: dict[str, str] = {}
        self._declared_edges()
        for st in self.statements.values():
            if st.cases and st.kind != "submission":
                if st.read_by == "model":
                    self._edges_from_model(st)
                else:
                    self._edges_of(st)
        self.adverse: dict[str, str] = {}
        for e in sorted(self.edges, key=lambda e: not e.declared):
            if e.treatment in ADVERSE and e.dst not in self.adverse and e.src != e.dst:
                by = self.cases[e.src].name if e.src in self.cases else self.docs[e.doc].title
                self.adverse[e.dst] = f"{e.treatment} by {by}"
        for d in self.judgments:
            if d.status == "past" and d.case:
                self.adverse[d.case] = d.status_label or "declared past"
        for c, label in self.noted.items():
            self.adverse.setdefault(c, label)
        # Search index.
        self.df: Counter[str] = Counter()
        self.terms: dict[str, Counter[str]] = {}
        for st in self.statements.values():
            tf = Counter(_terms(st.text + " " + st.quote))
            self.terms[st.id] = tf
            self.df.update(tf.keys())
        self.avg_len = sum(sum(t.values()) for t in self.terms.values()) / max(1, len(self.terms))

    # -------------------------------------------------------- helpers

    def _opinion(self, heading: str, doc: Doc) -> str:
        """The opinion a passage belongs to: its heading "Opinion of X", or the judgment's
        author when the judgment has no such headings (a single opinion)."""
        for seg in reversed([s.strip() for s in heading.split(" > ")]):
            if seg.lower().startswith("opinion of "):
                return _judge_name(seg[11:].strip())
        if doc.judgment and doc.judgment.get("author") and doc.id not in self._with_opinions:
            return _judge_name(doc.judgment["author"])
        return ""

    def _is_bench(self, speaker: str, doc: Doc) -> bool:
        """Whether ``speaker`` names a judge of this judgment's bench ("R.F. Nariman",
        "Chandrachud J"): what a judge stresses or maintains is the Court's reasoning."""
        cache = self.__dict__.setdefault("_bench_words", {})
        if doc.id not in cache:
            names = [*doc.judgment.get("bench", ()), doc.judgment.get("author", "")]  # type: ignore[union-attr]
            names += [p["heading"].split(" > ")[-1][11:] for p in self.passages.values()
                      if p["doc"] == doc.id and p["heading"].split(" > ")[-1].lower().startswith("opinion of ")]
            cache[doc.id] = {w for n in names for w in re.findall(r"[a-z]{4,}", n.lower())} - {
                "chief", "justice", "himself", "opinion", "court"}
        words = set(re.findall(r"[a-z]{4,}", speaker.lower()))
        return bool(words & cache[doc.id]) and not _PARTY_WORDS.search(speaker)

    def _own_court(self, speaker: str, doc: Doc) -> bool:
        """Whether a court-sounding speaker is this judgment's own court: "this Court", "we",
        "The Court", a judge of the bench, or the court the title names ("Supreme Court")."""
        sp = speaker.lower()
        court = (doc.judgment or {}).get("court", "").lower()
        if _OWN_COURT.search(sp) or self._is_bench(speaker, doc) or re.fullmatch(
                r"(?:the |this |his |her |its |their )?(?:court|bench|majority|(?:main |leading |concurring |separate )?"
                r"(?:opinion|judgment|judgement|order|decision))", sp):
            return True
        if court and (court in sp or sp.removeprefix("the ") in court):
            return not re.search(r"\b(?:u\.?s\.?|united states|american|canad\w*|european|south african?|english|"
                                 r"privy|house of lords|kenya\w*|botswana|belize|hong kong|philippine\w*)\b", sp)
        return not _COURT_WORDS.search(sp)  # a judge named in the text, not a court

    def _cited(self, text: str, reading: Reading, cases: list[str], doc: Doc) -> str | None:
        """The case whose holding a court's statement reports ("In Lawrence, the Court held
        ..."), when it is not the judgment's own."""
        own = doc.case
        lead = text[:max(0, reading.verb_at)]
        after = text[reading.verb_end:reading.verb_end + 80]
        for cid in cases:
            if cid == own:
                continue
            c = self.cases[cid]
            for n in [*c.names, *c.short]:
                if n and (n in lead or re.match(rf"\s*(?:that\s+)?in\s+{re.escape(n)}", after)):
                    return cid
        return None

    def _locate(self, text: str, cid: str) -> int:
        c = self.cases[cid]
        best = -1
        for n in sorted([*c.names, *c.short], key=len, reverse=True):
            m = re.search(rf"(?<![A-Za-z]){re.escape(n)}(?![A-Za-z])", text)
            if m and (best < 0 or m.start() < best):
                best = m.start()
        return best

    def _edges_of(self, st: Statement) -> None:
        doc = self.docs[st.doc]
        own = doc.case
        t = treatment_of(st.text)
        located = sorted(((self._locate(st.text, c), c) for c in st.cases), key=lambda x: (x[0] < 0, x[0]))
        if t is None:
            if own:
                for _, c in located:
                    if c != own:
                        self.edges.append(Edge(own, c, "referred to", st.id, st.doc, st.opinion))
            return
        name, a, b = t
        before = [c for p, c in located if 0 <= p < a]
        after = [c for p, c in located if p > b]  # a case the text does not name cannot be the object
        if _PASSIVE.search(st.text[:a]):
            objects, subj = before[-1:], None
            by = re.match(r"\s*(?:\w+\s+)?by\s+", st.text[b:])
            if by and after:
                subj = after[0]
        else:
            objects, subj = after[:1] or [], (before[-1] if before else None)
        if subj is None and name in ADVERSE:
            # "Bowers was overruled", "The U.S. Supreme Court overruled Gobitis": the document's
            # own court overruled it only when the statement says so ("this Court", "we").
            lead = st.text[:a]
            if own and not _PASSIVE.search(lead) and (not lead.strip() or _OWN_COURT.search(lead)):
                subj = own
            else:
                for c in objects:
                    if c != own:
                        self.noted.setdefault(c, f"{name} (noted in {self.docs[st.doc].title})")
                objects = []
        subj = subj or own
        if subj is None:
            return
        for c in objects:
            if c != subj:
                self.edges.append(Edge(subj, c, name, st.id, st.doc, st.opinion))
        for _, c in located:
            if c not in objects and c != subj and own and c != own:
                self.edges.append(Edge(own, c, "referred to", st.id, st.doc, st.opinion))

    def _apply_readings(self, readings: dict[str, dict[str, Any]]) -> None:
        """Replace the wording rules' kind, speaker, cited holding and treatments with the
        model's, for every statement the model has read."""
        from dakc.legal_readings import context_of, item_of, key_of

        contexts: dict[str, str] = {}
        for st in self.statements.values():
            ctx = contexts.get(st.doc)
            if ctx is None:
                ctx = contexts[st.doc] = context_of(self, st.doc)
            item, labels = item_of(self, st)
            r = readings.get(key_of(self.readings_fp, ctx, item))
            if r is None:
                continue
            doc = self.docs[st.doc]
            st.kind, st.speaker, st.read_by = r["kind"], r["speaker"] if r["kind"] != "statement" else "", "model"
            st.cited_holding = None
            if doc.judgment and st.kind in ("holding", "observation") and r["court"] == "other":
                cited = labels.get(r["cited"])
                st.cited_holding = cited if cited and cited != doc.case else "*"
            st.treatments = [(labels[t["case"]], t["treatment"],
                              doc.case if t["by"] == "this" else labels.get(t["by"]) if t["by"] else None)
                             for t in r["treatments"]]

    def _edges_from_model(self, st: Statement) -> None:
        """Edges from the model's treatments. A treatment without a subject is the document's
        own court's, except an adverse one, which is only noted (the court may be reporting
        another court's overruling)."""
        doc = self.docs[st.doc]
        own = doc.case
        treated = set()
        for cid, name, by in st.treatments:
            treated.add(cid)
            if name == "referred to":
                if own and cid != own:
                    self.edges.append(Edge(own, cid, name, st.id, st.doc, st.opinion))
                continue
            if by is None and name in ADVERSE:
                if cid != own:
                    self.noted.setdefault(cid, f"{name} (noted in {doc.title})")
                continue
            subj = by or own
            if subj and subj != cid:
                self.edges.append(Edge(subj, cid, name, st.id, st.doc, st.opinion))
        for cid in st.cases:
            if cid not in treated and own and cid != own:
                self.edges.append(Edge(own, cid, "referred to", st.id, st.doc, st.opinion))

    def _declared_edges(self) -> None:
        """Edges the configuration states: a judgment declared past with a label naming the
        judgment that reversed or overruled it ("overruled by the Supreme Court in Navtej Singh
        Johar (2018)")."""
        for d in self.judgments:
            if d.status != "past" or not d.status_label or not d.case:
                continue
            t = treatment_of(d.status_label)
            words = set(re.findall(r"[a-z]{2,}", d.status_label.lower()))
            by = [j for j in self.judgments if j.case and j.case != d.case
                  and _subset(_party_tokens(_parties(j.judgment["name"])[0]) & words or frozenset({"\0"}), frozenset(words))]  # type: ignore[index]
            if t and t[0] in ADVERSE and len(by) == 1:
                self.edges.append(Edge(by[0].case, d.case, t[0], "", by[0].id, "", declared=True))  # type: ignore[arg-type]

    def _merge_same_sentence(self) -> None:
        """One statement per quoted sentence. The extractor often reads one sentence as two or
        three claims (the counsel's point, and the reports it rests on); a practitioner cites the
        sentence once. The merged statement keeps every reading, the strongest kind (a holding
        over an observation over a submission), and every case and provision any reading names."""
        rank = {k: i for i, k in enumerate(("holding", "observation", "submission", "view", "statement"))}
        first: dict[tuple[str, tuple[int, ...]], Statement] = {}
        for sid in list(self.statements):
            st = self.statements[sid]
            if not st.sentences:
                continue
            key = (st.passage, tuple(st.sentences))
            keep = first.get(key)
            if keep is None:
                first[key] = st
                continue
            keep.readings.append(st.text)
            if rank[st.kind] < rank[keep.kind]:
                keep.kind, keep.speaker, keep.text = st.kind, st.speaker, st.text
            keep.cited_holding = keep.cited_holding or st.cited_holding
            keep.cases = list(dict.fromkeys(keep.cases + st.cases))
            keep.provisions = list(dict.fromkeys(keep.provisions + st.provisions))
            del self.statements[sid]

    def _resolve_statutes(self) -> None:
        """A provision named without its statute ("Section 377") takes the statute the
        knowledge base names most often with that number ("Section 377 · IPC")."""
        named: dict[str, Counter[str]] = defaultdict(Counter)
        for st in self.statements.values():
            for p in st.provisions:
                if " · " in p:
                    base, s = p.split(" · ", 1)
                    named[base][s] += 1
        for st in self.statements.values():
            st.provisions = list(dict.fromkeys(
                p if " · " in p or p not in named else f"{p} · {named[p].most_common(1)[0][0]}" for p in st.provisions))

    def citation(self, st: Statement) -> str:
        d = self.docs[st.doc]
        if d.judgment:
            j = d.judgment
            parts = [f"{j['name']} ({j['court']}, {j['date']})"]
            if st.opinion and len([o for o in self.opinions(d.id)]) > 1:
                parts.append(f"per {st.opinion}")
            if st.para:
                parts.append(f"para {st.para}")
            return ", ".join(parts)
        return f"{d.title}" + (f" ({d.site})" if d.site else "")

    def opinions(self, doc_id: str) -> list[str]:
        cache = self.__dict__.setdefault("_opinions", {})
        if doc_id not in cache:
            seen: dict[str, None] = {}
            for st in self.statements.values():
                if st.doc == doc_id and st.opinion:
                    seen.setdefault(st.opinion, None)
            cache[doc_id] = list(seen)
        return cache[doc_id]

    def search(self, query: str, limit: int = 60, docs: set[str] | None = None, provision: str | None = None) -> list[tuple[float, Statement]]:
        q = list(dict.fromkeys(_terms(query)))
        n = len(self.terms)
        scored = []
        phrase = query.lower().strip()
        for sid, tf in self.terms.items():
            st = self.statements[sid]
            if docs is not None and st.doc not in docs:
                continue
            if provision and provision not in st.provisions:
                continue
            if not q:
                scored.append((0.0, st))
                continue
            length = sum(tf.values())
            s = 0.0
            for t in q:
                f = tf.get(t, 0)
                if f:
                    idf = math.log(1 + (n - self.df[t] + 0.5) / (self.df[t] + 0.5))
                    s += idf * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * length / self.avg_len))
            if s <= 0:
                continue
            covered = sum(1 for t in q if t in tf) / len(q)
            s *= 0.5 + covered
            if len(phrase) > 8 and phrase in (st.text + " " + st.quote).lower():
                s *= 1.5
            if st.kind in ("holding", "observation"):
                s *= 1.15
            scored.append((s, st))
        scored.sort(key=lambda x: -x[0])
        return scored[:limit]


_CACHE: dict[str, LegalIndex] = {}
_LOCK = threading.Lock()


_FPS: dict[str, tuple[str, str]] = {}  # provider settings -> (readings fingerprint, error)
_STALE: set[str] = set()


def readings_settings(kb: Any) -> tuple[Any, str, str]:
    """``[legal]`` of the workspace, the fingerprint the model's readings are cached under
    ("" when the rules read), and why the model is not used although configured."""
    from dakc.legal_readings import Settings, fingerprint

    try:
        settings = Settings.of(kb.workspace)
    except (TypeError, ValueError) as exc:
        return Settings("rules", "invalid", note=f"dakc.toml: {exc}"), "", f"dakc.toml: {exc}"
    if settings.mode != "llm":
        return settings, "", settings.note
    sk = f"{settings.provider}:{json.dumps(settings.options, sort_keys=True, default=str)}"
    if sk not in _FPS:
        try:
            _FPS[sk] = (fingerprint(settings.client()), "")
        except Exception as exc:  # noqa: BLE001 - a misconfigured provider leaves the desk to the rules
            _FPS[sk] = ("", f"provider {settings.provider!r}: {exc}")
    fp, error = _FPS[sk]
    return settings, fp, error


def invalidate(kb: Any) -> None:
    """Rebuild the index on its next use: the model has read more statements."""
    with _LOCK:
        _STALE.add(str(kb.workspace.state_dir))


def index_for(kb: Any) -> LegalIndex:
    """The legal index of a knowledge base, rebuilt when a build commits, the configuration
    (scope rules, ``[legal]``) changes, or the model has read more statements."""
    from dakc.legal_readings import Cache, status

    state = kb.workspace.state_dir
    rules = [(r.pattern, r.status, r.label) for r in kb.workspace.config.conflict_rules]
    _, fp, _ = readings_settings(kb)
    key = f"{state}:{kb.store.head}:{rules!r}:{fp}"
    with _LOCK:
        ix = _CACHE.get(key)
        stale = str(state) in _STALE
        if ix is not None and fp and not stale and not status(state).get("running") \
                and (state / "legal-readings.db").exists():
            cache = Cache(state)  # another process (`dakc legal`) may have read more
            try:
                stale = cache.count(fp) != ix.readings_count
            finally:
                cache.close()
        if ix is None or stale:
            for k in [k for k in _CACHE if k.startswith(f"{state}:")]:
                del _CACHE[k]
            _STALE.discard(str(state))
            readings: dict[str, dict[str, Any]] = {}
            if fp:
                cache = Cache(state)
                try:
                    readings = cache.load(fp)
                finally:
                    cache.close()
            ix = _CACHE[key] = LegalIndex(kb, readings, fp)
            ix.readings_count = len(readings)
        return ix
