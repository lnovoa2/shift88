"""Plain-text parser — reads content, attempts to split by blank-line blocks."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List

from ..model import DocFormat, SupportLevel
from . import ParsedDocument, register


def _text_sections(text: str) -> List[Dict]:
    """Produce pseudo-sections from plain text using blank lines + capitalised lines."""
    sections: List[Dict] = []
    current_title = ""
    buffer: List[str] = []

    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        # Lines in ALL-CAPS or ending with ':' followed by blank look like headings
        is_heading = (
            stripped
            and (
                re.match(r"^[A-Z][A-Z\s\-_]{3,}$", stripped)
                or re.match(r"^[A-Z][^.!?]{0,60}:$", stripped)
            )
        )
        if is_heading and "".join(buffer).strip():
            sections.append({"level": 1, "title": current_title, "content": "".join(buffer).strip()})
            current_title = stripped.rstrip(":")
            buffer = []
        else:
            if is_heading and not "".join(buffer).strip():
                current_title = stripped.rstrip(":")
            else:
                buffer.append(line)

    if buffer:
        sections.append({"level": 1, "title": current_title, "content": "".join(buffer).strip()})
    return sections or [{"level": 0, "title": "", "content": text.strip()}]


@register(DocFormat.PLAIN_TEXT)
def parse_text(path: Path) -> ParsedDocument:
    text = path.read_text(encoding="utf-8", errors="replace")
    return ParsedDocument(
        path=str(path),
        format=DocFormat.PLAIN_TEXT,
        support_level=SupportLevel.FULL,
        raw_text=text,
        sections=_text_sections(text),
    )
