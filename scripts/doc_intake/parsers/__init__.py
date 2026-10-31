"""
parsers — Format-specific document parsers.

Each parser takes a file path and returns a ParsedDocument.
The registry maps DocFormat → parser function so new formats can be
added without touching control flow in the pipeline.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional  # noqa: F401

from error_groups import BEST_EFFORT

from ..model import DocFormat, SupportLevel


@dataclass
class ParsedDocument:
    path: str
    format: DocFormat
    support_level: SupportLevel
    raw_text: str = ""
    sections: List[Dict] = field(default_factory=list)  # [{title, level, content}]
    metadata: Dict = field(default_factory=dict)
    parse_error: str = ""
    is_legacy_doc_prep: bool = False


# ── Registry ──────────────────────────────────────────────────────────────────

ParserFn = Callable[[Path], ParsedDocument]
_REGISTRY: Dict[DocFormat, ParserFn] = {}


def register(fmt: DocFormat):
    def decorator(fn: ParserFn) -> ParserFn:
        _REGISTRY[fmt] = fn
        return fn
    return decorator


def parse(path: Path, fmt: DocFormat) -> ParsedDocument:
    fn = _REGISTRY.get(fmt)
    if fn is None:
        return ParsedDocument(
            path=str(path),
            format=fmt,
            support_level=SupportLevel.NOT_SUPPORTED,
            parse_error=f"No parser registered for format {fmt.value}",
        )
    try:
        return fn(path)
    except BEST_EFFORT as exc:  # noqa: BLE001
        return ParsedDocument(
            path=str(path),
            format=fmt,
            support_level=SupportLevel.PARTIAL,
            parse_error=str(exc),
        )


# Import parsers to trigger registration
from . import (
    legacy_doc_prep_parser,  # noqa: E402, F401
    markdown_parser,  # noqa: E402, F401
    structured_parser,  # noqa: E402, F401
    text_parser,  # noqa: E402, F401
)
