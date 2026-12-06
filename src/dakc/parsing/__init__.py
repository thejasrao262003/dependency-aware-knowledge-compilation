"""Turn source files into ordered text blocks, and text into sentences.

Supported: Markdown, plain text, HTML, JSON and PDF (PyMuPDF, optional extra; paragraphs,
headings and OCR of scanned pages are in :mod:`dakc.parsing.pdf`).
Each parser returns blocks in document order. Headings are kept as context but
are not passages; code blocks are dropped (they are not prose claims). Markdown
table rows become one block each, with every cell labelled by its column header
("Row — Header: value; Header: value."), so a fact taken from a table still says
which column it belongs to.

In Markdown paragraphs and list items, an HTML comment written after a sentence
(``... TTL. <!-- t:3f9a12c4 -->``) is not text: it is kept as that sentence's
metadata (:attr:`Block.refs`), outside the block's text and every hash, so editing
a comment never re-extracts anything.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from dakc.hashing import h, normalize_text
from dakc.parsing.pdf import OCRError, ParseOptions

__all__ = ["Block", "OCRError", "ParseError", "ParseOptions", "ParsedDocument", "parse_bytes", "source_type_for",
           "split_sentences"]

SUFFIX_TYPES = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".txt": "text",
    ".text": "text",
    ".html": "html",
    ".htm": "html",
    ".json": "json",
    ".pdf": "pdf",
}


class ParseError(Exception):
    pass


@dataclass(frozen=True)
class Block:
    text: str
    kind: str  # paragraph | list_item | heading | pdf_block | json_field
    heading: str = ""
    # Markdown paragraphs and list items only. For each sentence of ``text``
    # (``split_sentences(text)``, same order), the bodies of the HTML comments written
    # after it: ``<!-- t:3f9a12c4 -->`` gives ``"t:3f9a12c4"``. Empty when the block has
    # no comment. Never part of ``text``, so never part of a passage id or any hash.
    refs: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class ParsedDocument:
    source_type: str
    blocks: tuple[Block, ...]
    # Notes for the compile report, e.g. scanned pages skipped because Tesseract is not
    # installed. Not part of any hash.
    warnings: tuple[str, ...] = ()

    @property
    def body_blocks(self) -> tuple[Block, ...]:
        return tuple(b for b in self.blocks if b.kind != "heading")

    @property
    def text_hash(self) -> str:
        """Hash of the extracted text (independent of formatting-only changes)."""
        return h("\n\n".join(f"{b.kind}\x1f{b.text}" for b in self.blocks))


def source_type_for(path: Path) -> str | None:
    return SUFFIX_TYPES.get(path.suffix.lower())


def parse_bytes(raw: bytes, source_type: str, options: ParseOptions | None = None) -> ParsedDocument:
    """The blocks of one source. ``options`` (``[parsing]``) only change how PDFs are read.
    Raises :class:`ParseError` for a document that cannot be parsed, and :class:`OCRError`
    when OCR fails on a page that needs it."""
    warnings: list[str] = []
    if source_type == "pdf":
        parsed = _parse_pdf(raw, options or ParseOptions(), warnings)
    else:
        try:
            parser = _PARSERS[source_type]
        except KeyError as exc:
            raise ParseError(f"unsupported source type {source_type!r}") from exc
        parsed = parser(raw)
    blocks = [Block(normalize_text(b.text), b.kind, b.heading, b.refs) for b in parsed]
    return ParsedDocument(source_type, tuple(b for b in blocks if b.text), tuple(warnings))


# --------------------------------------------------------------------------- #
# Sentences
# --------------------------------------------------------------------------- #

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")
# A period that ends one of these does not end the sentence ("Naz Foundation v. Government
# of NCT of Delhi", "Writ Petition No. 7455", "Vol. 2", "pp. 10-12", "e.g. Kafka").
_ABBREVIATIONS = frozenset(
    "v vs no nos vol vols mr mrs ms dr prof hon smt shri sh ors anr retd p pp para paras art arts sec secs "
    "cl co ltd inc corp st jr sr cf viz eg ie ed eds al govt ch fig figs supp edn approx rs nr".split())
_LAST_WORD = re.compile(r"(?<![A-Za-z0-9.])([A-Za-z][A-Za-z.]*)\.$")
_INITIALS = re.compile(r"^(?:[A-Z]\.)*[A-Z]$")  # "S", "K.S", "U.S", "G.S"
_NUMBERING = re.compile(r"^\(?(?:\d{1,3}|[ivxlc]{1,6}|[a-z])[.)]$", re.I)  # "15.", "(iv)", "b)"


def split_sentences(text: str) -> list[str]:
    """Split text into sentences: after ``.``, ``!`` or ``?`` and whitespace, before an
    uppercase letter, a digit, a quote or an opening bracket; but not after a common
    abbreviation ("v.", "No.", "Vol.", "pp.", "e.g.") or initials ("S.", "U.S."), and a
    paragraph number ("15.") stays with the sentence it numbers. Deterministic on
    purpose: claim evidence, sentence reuse and comment refs are all indices into this
    list, so every part of DAKC must split the same way.

    Part of the public API since 0.8; the splitting rules are versioned by PARSER
    (:data:`dakc.versions.PARSER`).
    """
    out: list[str] = []
    start = 0
    for m in _SENT_SPLIT.finditer(text):
        word = _LAST_WORD.search(text, start, m.start())
        if word and (word.group(1).replace(".", "").casefold() in _ABBREVIATIONS or _INITIALS.match(word.group(1))):
            continue
        out.append(text[start:m.start()].strip())
        start = m.end()
    out.append(text[start:].strip())
    sentences: list[str] = []
    for s in out:
        if not s:
            continue
        if sentences and _NUMBERING.match(sentences[-1]):
            sentences[-1] = f"{sentences[-1]} {s}"
        else:
            sentences.append(s)
    return sentences


# --------------------------------------------------------------------------- #


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8-sig", errors="replace")


def _strip_front_matter(text: str) -> str:
    if text.startswith("---\n") or text.startswith("---\r\n"):
        end = text.find("\n---", 4)
        if end != -1:
            nl = text.find("\n", end + 4)
            return text[nl + 1 :] if nl != -1 else ""
    return text


def _parse_markdown(raw: bytes) -> list[Block]:
    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").enable("table").parse(_strip_front_matter(_decode(raw)))
    blocks: list[Block] = []
    headings: dict[int, str] = {}
    in_list = 0
    pending_heading: int | None = None
    header: list[str] = []  # current table's column headers
    row: list[str] | None = None  # cells of the table row being read
    in_thead = False
    for i, tok in enumerate(tokens):
        if tok.type == "thead_open":
            in_thead, header = True, []
        elif tok.type == "thead_close":
            in_thead = False
        elif tok.type == "tr_open":
            row = []
        elif tok.type == "tr_close":
            if in_thead:
                header = row or []
            else:
                text = _table_row_text(header, row or [])
                if text:
                    blocks.append(Block(text, "table_row", _heading_path(headings, 99)))
            row = None
        elif tok.type == "inline" and row is not None:
            row.append(_inline_text(tok).strip())
        elif tok.type in ("bullet_list_open", "ordered_list_open"):
            in_list += 1
        elif tok.type in ("bullet_list_close", "ordered_list_close"):
            in_list -= 1
        elif tok.type == "heading_open":
            pending_heading = int(tok.tag[1:])
        elif tok.type == "inline":
            text = _inline_text(tok)
            if pending_heading is not None:
                level = pending_heading
                headings = {k: v for k, v in headings.items() if k < level}
                headings[level] = text
                blocks.append(Block(text, "heading", _heading_path(headings, level - 1)))
                pending_heading = None
            else:
                kind = "list_item" if in_list else "paragraph"
                text, refs = _text_and_refs(_inline_parts(tok))
                blocks.append(Block(text, kind, _heading_path(headings, 99), refs))
        elif tok.type == "heading_close":
            pending_heading = None
    return blocks


def _table_row_text(header: list[str], cells: list[str]) -> str:
    """One table row as a self-describing statement. An unlabelled first column is
    the row's label: ``| | A | B |`` / ``| x | 1 | 2 |`` gives ``"x — A: 1; B: 2."``."""
    label, parts = "", []
    for i, cell in enumerate(cells):
        if not cell:
            continue
        head = header[i] if i < len(header) else ""
        if i == 0 and not head:
            label = cell
        else:
            parts.append(f"{head}: {cell}" if head else cell)
    body = "; ".join(parts)
    text = f"{label} — {body}" if label and body else (label or body)
    return text if not text or text.endswith((".", "!", "?")) else text + "."


class _Comment(NamedTuple):
    body: str


_COMMENT = re.compile(r"<!--(.*?)-->", re.DOTALL)


def _inline_parts(tok) -> list[str | _Comment]:  # markdown_it Token
    """The inline text of a token, in order, with its HTML comments as :class:`_Comment`.
    Other inline HTML is dropped, as are empty comments."""
    if not tok.children:
        return [tok.content]
    parts: list[str | _Comment] = []
    for child in tok.children:
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
        elif child.type == "image":
            parts.append(child.content)
        elif child.type == "html_inline":
            parts += [_Comment(m.group(1).strip()) for m in _COMMENT.finditer(child.content) if m.group(1).strip()]
    return parts


def _inline_text(tok) -> str:  # markdown_it Token
    return "".join(p for p in _inline_parts(tok) if isinstance(p, str))


def _text_and_refs(parts: list[str | _Comment]) -> tuple[str, tuple[tuple[str, ...], ...]]:
    """The text of the parts, and the comment bodies of each of its sentences.

    A comment belongs to the sentence its preceding text ends in: the sentence it
    follows (``A. <!-- c --> B.``: sentence 0), the one it sits in, or the first
    sentence when nothing precedes it. The text is exactly what it would be without
    the comments, so adding, editing or removing one changes no passage."""
    text = "".join(p for p in parts if isinstance(p, str))
    if not any(isinstance(p, _Comment) for p in parts):
        return text, ()
    n = len(split_sentences(normalize_text(text)))
    if not n:
        return text, ()
    refs: list[list[str]] = [[] for _ in range(n)]
    prefix: list[str] = []
    for p in parts:
        if isinstance(p, _Comment):
            i = len(split_sentences(normalize_text("".join(prefix)))) - 1
            refs[min(max(i, 0), n - 1)].append(p.body)
        else:
            prefix.append(p)
    return text, tuple(tuple(r) for r in refs)


def _heading_path(headings: dict[int, str], upto: int) -> str:
    return " > ".join(v for k, v in sorted(headings.items()) if k <= upto)


def _parse_text(raw: bytes) -> list[Block]:
    text = _decode(raw).replace("\r\n", "\n")
    return [Block(chunk, "paragraph") for chunk in text.split("\n\n") if chunk.strip()]


def _parse_html(raw: bytes) -> list[Block]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    blocks: list[Block] = []
    current = ""
    for el in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote", "dd", "dt"]):
        if el.name in ("p",) and el.find_parent(["li", "blockquote"]):
            continue
        text = el.get_text(" ", strip=True)
        if not text:
            continue
        if el.name.startswith("h"):
            current = text
            blocks.append(Block(text, "heading"))
        else:
            blocks.append(Block(text, "list_item" if el.name == "li" else "paragraph", current))
    return blocks


def _parse_json(raw: bytes) -> list[Block]:
    try:
        data = json.loads(_decode(raw))
    except json.JSONDecodeError as exc:
        raise ParseError(f"invalid JSON: {exc}") from exc
    blocks: list[Block] = []

    def walk(node, path: str) -> None:
        if isinstance(node, dict):
            for key in sorted(node):
                walk(node[key], f"{path}.{key}" if path else str(key))
        elif isinstance(node, list):
            for i, item in enumerate(node):
                walk(item, f"{path}[{i}]")
        elif node is not None:
            blocks.append(Block(f"{path}: {node}", "json_field", path.split(".")[0]))

    walk(data, "")
    return blocks


def _parse_pdf(raw: bytes, options: ParseOptions, warnings: list[str]) -> list[Block]:
    try:
        import pymupdf  # noqa: F401  PyMuPDF >= 1.24
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise ParseError("PDF support requires the 'pdf' extra: pip install 'dakc[pdf]'") from exc
    from dakc.parsing.pdf import parse_pdf

    try:
        blocks, notes = parse_pdf(raw, options)
    except OCRError:
        raise
    except Exception as exc:  # a damaged or encrypted file
        raise ParseError(f"cannot read the PDF: {type(exc).__name__}: {exc}") from exc
    warnings.extend(notes)
    return [Block(text, kind, heading) for text, kind, heading in blocks]


_PARSERS = {
    "markdown": _parse_markdown,
    "text": _parse_text,
    "html": _parse_html,
    "json": _parse_json,
}
