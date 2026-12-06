"""Fetch the Section 377 litigation into a DAKC knowledge base's source folder.

India's Section 377 (Indian Penal Code, 1860) criminalised "carnal intercourse against the
order of nature". Its constitutionality changed twice in nine years:

  2009  Delhi High Court, Naz Foundation v. Govt. of NCT of Delhi: read down for consenting adults
  2013  Supreme Court, Suresh Kumar Koushal v. Naz Foundation: reversed, Section 377 upheld
  2018  Supreme Court (five judges), Navtej Singh Johar v. Union of India: Koushal overruled

This script downloads the three judgments, the encyclopedia articles about them, and
commentary from the press and legal sites, and writes each as Markdown under
``.work/knowledge/``. Nothing third-party is stored in this repository: run it to build
the example. Requests are made one at a time, a few seconds apart, and cached.

    python examples/section-377/fetch.py          # then: dakc compile -w examples/section-377/.work
"""

from __future__ import annotations

import html
import html.parser
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

HERE = Path(__file__).resolve().parent
WORK = HERE / ".work"
CACHE = WORK / "cache"
OUT = WORK / "knowledge"
UA = "dakc-example/0.7 (+https://github.com/thejasrao262003/dependency-aware-knowledge-compilation)"

# The judgments, as published by Indian Kanoon (judgments may be reproduced: Copyright Act, 1957, s. 52(1)(q)).
JUDGMENTS = [
    ("judgments/2009-delhi-high-court-naz-foundation.md", "100472805",
     "Naz Foundation v. Govt. of NCT of Delhi (Delhi High Court, 2 July 2009)"),
    ("judgments/2013-supreme-court-koushal.md", "58730926",
     "Suresh Kumar Koushal v. Naz Foundation (Supreme Court, 11 December 2013)"),
    ("judgments/2018-supreme-court-navtej-singh-johar.md", "168671544",
     "Navtej Singh Johar v. Union of India (Supreme Court, 6 September 2018)"),
]
# Encyclopedia articles (Wikipedia, CC BY-SA 4.0), as plain text from its API.
WIKIPEDIA = [
    "Naz Foundation v. Govt. of NCT of Delhi",
    "Suresh Kumar Koushal v. Naz Foundation",
    "Navtej Singh Johar v. Union of India",
    "Section 377 of the Indian Penal Code",
    "LGBTQ rights in India",
]
# Commentary and reporting. Read for your own use; not redistributed here.
ARTICLES = [
    "https://www.scobserver.in/cases/navtej-singh-johar-v-union-of-india/",
    "https://www.scobserver.in/journal/3-section-377/",
    "https://www.livelaw.in/civilization-has-been-brutal-navtej-johar-section-377-and-the-supreme-courts-moment-of-atonement",
    "https://www.aljazeera.com/opinions/2018/9/7/india-decriminalises-gay-sex-another-win-for-the-supreme-court",
    "https://www.dawn.com/news/1434443",
    "https://www.thequint.com/news/india/supreme-court-judgment-four-judges-on-section-377",
    "https://www.thequint.com/explainers/section-377-case-supreme-court-hearing-explainer",
    "https://globalfreedomofexpression.columbia.edu/cases/koushal-v-naz-foundation/",
    "https://pucl.org/?p=1193",
    "https://blog.ipleaders.in/case-comment-navtej-singh-johar-v-union-india/",
    "https://oneindia.com/india/section-377-verdict-know-about-suresh-kumar-koushal-vs-naz-foundation-2770379.html",
]

client = httpx.Client(headers={"User-Agent": UA}, follow_redirects=True, timeout=60)


def get(url: str, name: str) -> str | None:
    """The page at ``url``, cached under ``name``; None when it cannot be fetched."""
    path = CACHE / name
    if path.exists():
        return path.read_text(encoding="utf-8")
    time.sleep(3)  # one request every few seconds
    try:
        r = client.get(url)
    except httpx.HTTPError as exc:
        print(f"  skipped {url}: {type(exc).__name__}")
        return None
    if r.status_code != 200:
        print(f"  skipped {url}: HTTP {r.status_code}")
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(r.text, encoding="utf-8")
    return r.text


class Blocks(html.parser.HTMLParser):
    """Headings and paragraphs of an HTML fragment, as Markdown blocks. Page furniture (scripts,
    navigation, banners, screen-reader text) is dropped by tag and by class."""

    KEEP = {"p": "", "blockquote": "> ", "h1": "## ", "h2": "## ", "h3": "### ", "h4": "#### ", "li": "- ", "pre": ""}
    SKIP = {"script", "style", "nav", "footer", "header", "aside", "form", "noscript", "figure", "button", "svg", "select"}
    SKIP_CLASS = re.compile(r"sr-only|premium|banner|covers|citetop|doc_citations|ad_|advert|share|social|newsletter|related")
    VOID = {"br", "img", "input", "meta", "link", "hr", "source", "wbr", "col", "area"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list[str] = []
        self._stack: list[tuple[str, bool]] = []  # (tag, skipped)
        self._tag: str | None = None
        self._buf: list[str] = []

    @property
    def _skipping(self) -> bool:
        return bool(self._stack) and self._stack[-1][1]

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            if tag == "br" and self._tag:
                self._buf.append(" ")
            return
        cls = dict(attrs).get("class") or ""
        skip = self._skipping or tag in self.SKIP or bool(self.SKIP_CLASS.search(cls))
        self._stack.append((tag, skip))
        if tag in self.KEEP and not skip:
            self._flush()
            self._tag = tag

    def handle_endtag(self, tag):
        if tag == self._tag:
            self._flush()
        while self._stack:  # close up to the matching tag (HTML in the wild is not always well formed)
            if self._stack.pop()[0] == tag:
                break

    def handle_data(self, data):
        if self._tag and not self._skipping:
            self._buf.append(data)

    def _flush(self):
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        if self._tag and text:
            self.blocks.append(self.KEEP[self._tag] + text)
        self._tag, self._buf = None, []


def markdown_of(fragment: str) -> list[str]:
    p = Blocks()
    p.feed(fragment)
    p._flush()
    return p.blocks


def div_inner(page: str, cls: str) -> str | None:
    """The inside of the first <div class="cls">, nested divs and all."""
    m = re.search(rf'<div class="{cls}"[^>]*>', page)
    if not m:
        return None
    depth, i = 1, m.end()
    for t in re.finditer(r"<(/?)div\b[^>]*>", page[m.end():]):
        depth += -1 if t.group(1) else 1
        if depth == 0:
            return page[m.end(): m.end() + t.start()]
    return page[m.end():]


# Where a judge's opinion starts: "G.S. SINGHVI, J." on its own, or after JUDGMENT / PART A
# ("JUDGMENT Dipak Misra, CJI (for himself and A.M. Khanwilkar, J.)").
JUDGE = r"(?:Dr\.?\s*)?[A-Z][A-Za-z.]*(?:\s+[A-Z][A-Za-z.]*){0,4},\s*(?:J|CJI|C\.J)\.?(?:\s*\(for himself and [^)]*\))?"
OPINION = re.compile(rf"^({JUDGE})$")
OPINION_AFTER = re.compile(rf"\b(?:JUDG(?:E)?MENT|PART A)\s+({JUDGE})")
CONTENTS_LINE = re.compile(r"…{2,}[….]*\s*\d+(?:\s*[-–]\s*\d+)?\b")
OPINION_LEADS = re.compile(rf"^({JUDGE})\s+CONTENTS\b")  # "Dipak Misra, CJI (...) CONTENTS ..."
# The page footers of the printed judgment, left inside sentences: "[WP(C)7455/2001] Page 32 of 105".
PAGE_MARKER = re.compile(r"\s*\[[^\]\n]{2,40}\]\s*Page \d+ of \d+\s*")


def judgment(name: str, doc: str, title: str) -> str | None:
    page = get(f"https://indiankanoon.org/doc/{doc}/", f"indiankanoon-{doc}.html")
    if page is None:
        return None
    fragment = div_inner(page, "judgments")
    if fragment is None:
        print(f"  skipped {name}: no judgment text in the page")
        return None
    out = [f"# {title}", "", f"_Source: https://indiankanoon.org/doc/{doc}/_", ""]
    for block in markdown_of(fragment):
        block = PAGE_MARKER.sub(" ", block).strip()
        plain = block.lstrip("#> -").strip()
        if not plain:
            continue
        whole, after, leads = OPINION.match(plain), OPINION_AFTER.search(plain), OPINION_LEADS.match(plain)
        if whole:
            out += [f"## Opinion of {whole.group(1)}", ""]
            continue
        if leads:
            out += [f"## Opinion of {leads.group(1)}", ""]
            continue  # the rest of the block is the opinion's table of contents
        if CONTENTS_LINE.search(plain):  # "(i) United States……… 118-122": the table of contents
            out += [f"## Opinion of {after.group(1)}", ""] if after else []
            continue
        out += [plain if block.startswith("#") else block, ""]  # the court's own title lines are body text here
        if after:
            out += [f"## Opinion of {after.group(1)}", ""]
    return "\n".join(out)


def wikipedia(title: str) -> str | None:
    api = ("https://en.wikipedia.org/w/api.php?action=query&prop=extracts&explaintext=1&redirects=1&format=json&titles="
           + quote(title))
    raw = get(api, f"wikipedia-{re.sub(r'[^a-z0-9]+', '-', title.lower())}.json")
    if raw is None:
        return None
    pages = json.loads(raw)["query"]["pages"]
    page = next(iter(pages.values()))
    if "extract" not in page:
        print(f"  skipped Wikipedia {title!r}: no such article")
        return None
    text = page["extract"]
    text = re.sub(r"^(={2,5})\s*(.*?)\s*\1\s*$", lambda m: "#" * len(m.group(1)) + " " + m.group(2), text, flags=re.M)
    text = re.split(r"\n#+ (?:See also|References|External links|Notes|Further reading)\n", text)[0]
    url = "https://en.wikipedia.org/wiki/" + quote(page["title"].replace(" ", "_"))
    return f"# {page['title']}\n\n_Source: {url} (Wikipedia, CC BY-SA 4.0)_\n\n{text.strip()}\n"


def article(url: str) -> tuple[str, str] | None:
    slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"^https?://(www\.)?", "", url).lower()).strip("-")[:90]
    page = get(url, f"article-{slug}.html")
    if page is None:
        return None
    t = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', page) or re.search(r"<title>(.*?)</title>", page, re.S)
    title = html.unescape(re.sub(r"\s+", " ", t.group(1))).strip() if t else slug
    body = re.search(r"<article[^>]*>(.*?)</article>", page, re.S)
    blocks = [b for b in markdown_of(body.group(1) if body else page) if len(b) > 60 or b.startswith("#")]
    if sum(len(b) for b in blocks) < 800:
        print(f"  skipped {url}: no article text found")
        return None
    site = re.sub(r"^https?://(www\.)?([^/]+).*", r"\2", url)
    return f"articles/{slug}.md", f"# {title}\n\n_Source: {url} ({site})_\n\n" + "\n\n".join(blocks) + "\n"


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    written = []
    print("judgments (Indian Kanoon):")
    for name, doc, title in JUDGMENTS:
        text = judgment(name, doc, title)
        if text:
            (OUT / name).parent.mkdir(parents=True, exist_ok=True)
            (OUT / name).write_text(text, encoding="utf-8")
            written.append(name)
            print(f"  {name}: {len(text):,} characters")
    print("encyclopedia (Wikipedia):")
    for title in WIKIPEDIA:
        text = wikipedia(title)
        if text:
            name = "wikipedia/" + re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") + ".md"
            (OUT / name).parent.mkdir(parents=True, exist_ok=True)
            (OUT / name).write_text(text, encoding="utf-8")
            written.append(name)
            print(f"  {name}: {len(text):,} characters")
    print("commentary and reporting:")
    for url in ARTICLES:
        got = article(url)
        if got:
            name, text = got
            (OUT / name).parent.mkdir(parents=True, exist_ok=True)
            (OUT / name).write_text(text, encoding="utf-8")
            written.append(name)
            print(f"  {name}: {len(text):,} characters")
    toml = WORK / "dakc.toml"
    if not toml.exists():
        toml.write_text('[dakc]\nsource_dir = "knowledge"\nprovider = "heuristic"\n\n'
                        "# Judgments state the law as of their date: the year in each path scopes them.\n", encoding="utf-8")
    print(f"\n{len(written)} documents in {OUT.relative_to(Path.cwd()) if OUT.is_relative_to(Path.cwd()) else OUT}")
    sys.exit(0 if written else 1)


if __name__ == "__main__":
    main()
