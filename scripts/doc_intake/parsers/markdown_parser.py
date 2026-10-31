"""Generic Markdown parser — extracts heading hierarchy and section content."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List

from ..model import DocFormat, SupportLevel
from . import ParsedDocument, register


def _parse_sections(text: str) -> List[Dict]:
    """Split a Markdown document into a flat list of {title, level, content}."""
    sections: List[Dict] = []
    current: Dict | None = None
    buffer: List[str] = []

    for line in text.splitlines(keepends=True):
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            if current is not None:
                current["content"] = "".join(buffer).strip()
                sections.append(current)
            current = {
                "level": len(m.group(1)),
                "title": m.group(2).strip(),
                "content": "",
            }
            buffer = []
        else:
            buffer.append(line)

    if current is not None:
        current["content"] = "".join(buffer).strip()
        sections.append(current)
    elif buffer:
        # Document with no headings — treat whole text as one section
        sections.append({"level": 0, "title": "", "content": "".join(buffer).strip()})

    return sections


@register(DocFormat.MARKDOWN)
def parse_markdown(path: Path) -> ParsedDocument:
    text = path.read_text(encoding="utf-8", errors="replace")
    sections = _parse_sections(text)
    return ParsedDocument(
        path=str(path),
        format=DocFormat.MARKDOWN,
        support_level=SupportLevel.FULL,
        raw_text=text,
        sections=sections,
    )
