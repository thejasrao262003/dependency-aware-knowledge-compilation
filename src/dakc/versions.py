"""Versions of DAKC's own deterministic logic.

Provider fingerprints cover what models and prompts produce. These constants
cover what DAKC's code produces. Bump one whenever the corresponding code would
produce different output for the same input. Every build records them, and a
mismatch with the store invalidates exactly the affected layer:

* PARSER             parsing and segmentation    -> re-parse every source
* CLAIM_IDENTITY     claim normalization / ids    -> re-derive every claim (from the extraction cache)
* ENTITY_RESOLUTION  entity keys, names, pairing  -> re-resolve entities (part of the config fingerprint)
* RENDER             page / summary / index text  -> re-render, no provider calls
* SUMMARY            topic summary structure      -> reconsider every topic (large ones are summarized in sections)
* PAGE               entity page structure        -> reconsider every page (hubs are written in sections)

A store whose builds predate this mechanism has no recorded versions and is
treated as outdated in every layer.
"""

PARSER = "parse/5"  # 2: Markdown tables parsed, one labelled block per row; 3: re-parsing refreshes the heading of unchanged passages;
# 4: the HTML comments written after a Markdown sentence are kept as passage metadata (refs); 5: PDFs are read as
# paragraphs with headings, without running headers, footers and page numbers, and scanned pages with OCR. The rules of
# split_sentences are part of this layer: changing them is a parser change (and, since claim evidence is
# stored as sentence indices, a claim-identity change too, so claims are re-derived from the cache).
CLAIM_IDENTITY = "claim-id/2"
ENTITY_RESOLUTION = "entity/1"
RENDER = "render/2"  # 2: claims that only past-scoped documents support are listed under History on their pages
SUMMARY = "summary/2"  # 2: topics with more than 64 pages are summarized hierarchically, in sections
PAGE = "page/2"  # 2: entity pages with more than 64 claims are written in sections grouped by source


def parser_version(parse_key: str = "") -> str:
    """The parser version a build records: :data:`PARSER` and, when given, the OCR setup
    (``ParseOptions.key()``), so changing ``[parsing]`` or installing Tesseract re-reads sources."""
    return f"{PARSER} {parse_key}" if parse_key else PARSER


def current(parse_key: str = "") -> dict[str, str]:
    return {
        "parser": parser_version(parse_key),
        "claim_identity": CLAIM_IDENTITY,
        "entity_resolution": ENTITY_RESOLUTION,
        "render": RENDER,
        "summary": SUMMARY,
        "page": PAGE,
    }
