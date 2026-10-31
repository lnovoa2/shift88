"""JSON/YAML structured document parsers."""
from __future__ import annotations

import json
from pathlib import Path

from ..model import DocFormat, SupportLevel
from . import ParsedDocument, register

try:
    import yaml as _yaml
    _HAS_YAML = True
except ImportError:
    _HAS_YAML = False


def _dict_to_sections(data: object, prefix: str = "", depth: int = 0) -> list:
    """Recursively convert a dict/list into pseudo-sections with depth-aware levels.

    depth 0 → level 1 (module heading), depth 1 → level 2 (submodule), deeper → level 3.
    Non-leaf nodes emit a parent section before recursing so the hierarchy is preserved.
    """
    sections = []
    level = min(depth + 1, 3)
    if isinstance(data, dict):
        for key, value in data.items():
            title = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, (dict, list)):
                sections.append({"level": level, "title": title, "content": ""})
                sections.extend(_dict_to_sections(value, title, depth + 1))
            else:
                sections.append({"level": level, "title": title, "content": str(value)})
    elif isinstance(data, list):
        for i, item in enumerate(data):
            sections.extend(_dict_to_sections(item, f"{prefix}[{i}]", depth))
    else:
        sections.append({"level": level, "title": prefix, "content": str(data)})
    return sections


def _extract_module_list_sections(data: dict) -> list:
    """When a JSON has a top-level 'modules' list of titled objects, return them as
    level-1 sections.  'metadata' and other non-module keys are skipped; they hold
    administrative info, not migration content."""
    modules_val = data.get("modules")
    if not isinstance(modules_val, list):
        return []
    sections = []
    for item in modules_val:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or "").strip()
        if not title:
            continue
        desc = str(item.get("description") or "").strip()
        sections.append({"level": 1, "title": title, "content": desc})
    return sections


@register(DocFormat.JSON_STRUCTURED)
def parse_json(path: Path) -> ParsedDocument:
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return ParsedDocument(
            path=str(path),
            format=DocFormat.JSON_STRUCTURED,
            support_level=SupportLevel.PARTIAL,
            raw_text=text,
            parse_error=str(exc),
        )
    if isinstance(data, dict):
        sections = _extract_module_list_sections(data) or _dict_to_sections(data)
    else:
        sections = _dict_to_sections(data)
    return ParsedDocument(
        path=str(path),
        format=DocFormat.JSON_STRUCTURED,
        support_level=SupportLevel.FULL,
        raw_text=text,
        sections=sections,
        metadata=data if isinstance(data, dict) else {},
    )


@register(DocFormat.YAML_STRUCTURED)
def parse_yaml(path: Path) -> ParsedDocument:
    text = path.read_text(encoding="utf-8", errors="replace")
    if not _HAS_YAML:
        return ParsedDocument(
            path=str(path),
            format=DocFormat.YAML_STRUCTURED,
            support_level=SupportLevel.DETECTED_NOT_PROCESSABLE,
            raw_text=text,
            parse_error="PyYAML not installed; cannot parse YAML",
        )
    try:
        data = _yaml.safe_load(text)
    except (_yaml.YAMLError, ValueError) as exc:
        return ParsedDocument(
            path=str(path),
            format=DocFormat.YAML_STRUCTURED,
            support_level=SupportLevel.PARTIAL,
            raw_text=text,
            parse_error=str(exc),
        )
    return ParsedDocument(
        path=str(path),
        format=DocFormat.YAML_STRUCTURED,
        support_level=SupportLevel.FULL,
        raw_text=text,
        sections=_dict_to_sections(data or {}),
        metadata=data if isinstance(data, dict) else {},
    )
