"""
LegacyDocPrep-structured spec parser.

A 03-*.md file inside a 02-* directory is assumed to come from LegacyDocPrep.
This parser is a fast-path: instead of running general NLP extraction it
directly reads the well-known section structure and populates a ParsedDocument
with rich metadata already aligned to the canonical model.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List

from ..model import DocFormat, SupportLevel
from . import ParsedDocument, register
from .markdown_parser import _parse_sections

_KNOWN_SECTIONS = {
    "executive summary",
    "functional description",
    "business rules",
    "actors",
    "frontend",
    "backend",
    "integrations",
    "data",
    "inputs",
    "outputs",
    "dependencies",
    "non-functional requirements",
    "exceptions",
    "risks",
    "gaps",
}


def _extract_metadata(sections: List[Dict]) -> Dict:
    """Pull parent module, date, title from first two sections."""
    meta: Dict = {}
    for s in sections[:3]:
        content = s.get("content", "")
        m = re.search(r"\*\*Parent Module\*\*:\s*([^|]+)", content)
        if m:
            meta["parent_module"] = m.group(1).strip()
        m = re.search(r"\*\*Date\*\*:\s*(\S+)", content)
        if m:
            meta["date"] = m.group(1).strip()
        title = s.get("title", "")
        if title.lower().startswith("functional specification"):
            meta["spec_title"] = re.sub(r"^functional specification:\s*", "", title, flags=re.I).strip()
    return meta


@register(DocFormat.LEGACY_DOC_PREP_STRUCTURED)
def parse_legacy_doc_prep(path: Path) -> ParsedDocument:
    text = path.read_text(encoding="utf-8", errors="replace")
    sections = _parse_sections(text)
    meta = _extract_metadata(sections)

    # Annotate each section with whether it's a known LegacyDocPrep section
    for s in sections:
        s["is_known"] = s["title"].lower().strip() in _known_lower()

    return ParsedDocument(
        path=str(path),
        format=DocFormat.LEGACY_DOC_PREP_STRUCTURED,
        support_level=SupportLevel.FULL,
        raw_text=text,
        sections=sections,
        metadata=meta,
        is_legacy_doc_prep=True,
    )


def _known_lower() -> frozenset:
    return frozenset(_KNOWN_SECTIONS)
