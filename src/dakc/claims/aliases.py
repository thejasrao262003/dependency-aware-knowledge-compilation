"""Entity names that likely mean the same thing, as [aliases] suggestions. Advisory: DAKC
never merges entities by itself; a suggestion takes effect only when it is added to
dakc.toml.

An extractor names one thing several ways ("Section 377", "Section 377 IPC", "Section 377
of the Indian Penal Code"; "Indian Constitution", "Constitution of India"), and each name
becomes its own entity page. Three patterns are suggested:

* a qualifier after a specific name: "<name> IPC", "<name> of the Indian Penal Code",
  "<name>, 1860". The base must contain a number or have two words or more, and its
  qualifiers must agree: "Supreme Court" is not linked to "Supreme Court of India" when
  "Supreme Court of Canada" is there too;
* an adjective for an "of" phrase: "Indian Constitution" / "Constitution of India";
* an acronym for words: "US Supreme Court" / "United States Supreme Court".
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

_TOKEN = re.compile(r"[A-Za-z0-9]+")
_YEAR = re.compile(r"^(1[0-9]|20|21)\d\d$")
_FILLER = {"of", "the", "and", "for", "in", "on", "a", "an"}


@dataclass(frozen=True)
class AliasGroup:
    canonical: str  # the name with the most claims
    names: tuple[str, ...]  # the other names, most claims first
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _tokens(name: str) -> list[str]:
    return _TOKEN.findall(name)


def _acronym(token: str) -> bool:
    return 2 <= len(token) <= 6 and token.isupper() and token.isalpha()


def _initials(tokens: list[str]) -> str:
    return "".join(t[0] for t in tokens if t.casefold() not in _FILLER and not t.isdigit()).upper()


def _same_word(a: str, b: str) -> bool:
    """A word and its adjective: "India"/"Indian", "Canada"/"Canadian", "Africa"/"African"."""
    a, b = a.casefold(), b.casefold()
    if a == b:
        return True
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 4 and long_.startswith(short[:-1]) and len(long_) - len(short) <= 3


def _content(tokens: list[str]) -> list[str]:
    return [t for t in tokens if t.casefold() not in _FILLER]


def _tails_agree(a: list[str], b: list[str]) -> bool:
    """Two qualifiers of one base can name the same thing: one's words are within the
    other's ("of the Constitution", "of the Indian Constitution"), or one is the other's
    acronym ("IPC", "of the Indian Penal Code"). Years must be the same: "Penal Code of
    1837" and "Penal Code, 1860" are two codes."""
    ya, yb = {t for t in a if _YEAR.match(t)}, {t for t in b if _YEAR.match(t)}
    if ya and yb and ya != yb:
        return False
    ca, cb = [t for t in _content(a) if not _YEAR.match(t)], [t for t in _content(b) if not _YEAR.match(t)]
    if not ca or not cb:
        return True
    if len(ca) == 1 and _acronym(ca[0]) and ca[0] == _initials(cb):
        return True
    if len(cb) == 1 and _acronym(cb[0]) and cb[0] == _initials(ca):
        return True
    small, big = sorted((ca, cb), key=len)
    return all(any(_same_word(s, t) for t in big) for s in small)


def _qualifier(base: str, tail: list[str]) -> bool:
    if any(t.casefold() in ("v", "vs", "versus") for t in tail):
        return False  # "Chief Justice of Andhra Pradesh v. Dixitulu" is a case, not a Chief Justice
    if len(tail) == 1 and (_YEAR.match(tail[0]) or _acronym(tail[0])):
        return True
    # "of ..." narrows a common noun ("fundamental rights of dignity" is not "fundamental
    # rights"); it only qualifies a proper name or a numbered one ("Law Commission of India").
    proper = any(ch.isupper() or ch.isdigit() for ch in base)
    return proper and len(tail) >= 2 and tail[0].casefold() == "of"


def _of_form(tokens: list[str]) -> tuple[list[str], list[str]] | None:
    """ "Constitution of India" -> (["Constitution"], ["India"])."""
    low = [t.casefold() for t in tokens]
    if "of" not in low[1:-1]:
        return None
    i = low.index("of", 1)
    rest = tokens[i + 1:]
    if rest and rest[0].casefold() == "the":
        rest = rest[1:]
    return (tokens[:i], rest) if rest else None


def alias_candidates(names: dict[str, int], aliased: set[str] | None = None) -> list[AliasGroup]:
    """``names``: entity name -> number of claims. ``aliased``: entity keys already in
    [aliases], left out. Returns groups of names that likely mean the same thing."""
    from dakc.hashing import entity_key

    aliased = aliased or set()
    names = {n: c for n, c in names.items() if entity_key(n) not in aliased and _tokens(n)}
    toks = {n: _tokens(n) for n in names}
    by_key: dict[tuple[str, ...], list[str]] = {}
    for n, t in toks.items():
        by_key.setdefault(tuple(x.casefold() for x in t), []).append(n)
    edges: list[tuple[str, str, str]] = []

    # 1. A qualifier after a specific base name.
    tails: dict[str, list[tuple[str, list[str]]]] = {}
    for n, t in toks.items():
        for cut in range(1, len(t)):
            base = by_key.get(tuple(x.casefold() for x in t[:cut]))
            if base and _qualifier(base[0], t[cut:]):
                for b in base:
                    if len(toks[b]) >= 2 or any(ch.isdigit() for ch in b):
                        tails.setdefault(b, []).append((n, t[cut:]))
    for base, found in tails.items():
        if all(_tails_agree(a, b) for i, (_, a) in enumerate(found) for _, b in found[i + 1:]):
            edges += [(base, n, "qualifier") for n, _ in found]

    # 2. An adjective for an "of" phrase: "Indian Constitution" = "Constitution of India".
    for n, t in toks.items():
        form = _of_form(t)
        if not form:
            continue
        head, place = form
        for m, u in toks.items():
            if m != n and len(u) == len(head) + len(place) and all(_same_word(a, b) for a, b in zip(u[len(place):], head)) \
                    and all(_same_word(a, b) for a, b in zip(u[:len(place)], place)) and u[:len(place)] != place:
                edges.append((m, n, "adjective"))

    # 3. An acronym for words: "US Supreme Court" = "United States Supreme Court". An
    # acronym that stands for different words here ("ECHR": the Court, the Convention)
    # is left alone.
    for n, t in toks.items():
        found_: list[tuple[str, tuple[str, ...]]] = []
        for i, tok in enumerate(t):
            if not _acronym(tok):
                continue
            before, after = [x.casefold() for x in t[:i]], [x.casefold() for x in t[i + 1:]]
            for m, u in toks.items():
                low = [x.casefold() for x in u]
                if m == n or len(u) <= len(t) or low[:len(before)] != before or (after and low[-len(after):] != after):
                    continue
                middle = u[len(before):len(u) - len(after)]
                proper = all(w[0].isupper() for w in _content(middle) if w.isalpha())  # not "majoritarian social morality"
                if len(middle) >= 2 and proper and _initials(middle) == tok:
                    found_.append((m, tuple(x.casefold() for x in _content(middle) if not x.isdigit())))
        if len({words for _, words in found_}) == 1:
            edges += [(n, m, "acronym") for m, _ in found_]

    # Groups: connected names, the one with the most claims first.
    parent = {n: n for n in names}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    reasons: dict[str, set[str]] = {}
    for a, b, why in edges:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
        reasons.setdefault(a, set()).add(why)
    groups: dict[str, list[str]] = {}
    for n in names:
        groups.setdefault(find(n), []).append(n)
    out = []
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda n: (-names[n], len(n), n))
        why = sorted({w for a, b, w in edges if a in members})
        out.append(AliasGroup(members[0], tuple(members[1:]), ", ".join(why)))
    out.sort(key=lambda g: (-sum(names[n] for n in (g.canonical, *g.names)), g.canonical))
    return out


def as_toml(groups: list[AliasGroup]) -> str:
    """The groups as an [aliases] table to paste into dakc.toml."""
    lines = ["[aliases]"]
    for g in groups:
        lines += [f'"{n}" = "{g.canonical}"'.replace("\\", "\\\\") for n in g.names]
    return "\n".join(lines) + "\n"
