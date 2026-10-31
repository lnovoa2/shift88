"""
extractor.py — Functional element extraction from parsed documents.

Converts ParsedDocument objects into ExtractionResult objects that carry
modules, submodules, evidence, gaps, and warnings.  All classification is
deterministic; the LLM extraction path is isolated behind extract_with_llm()
which is optional and never called here.

Anti-invention rules:
  - Every element comes from explicit text evidence.
  - Inferences are marked is_inferred=True.
  - Nothing is invented to fill gaps; gaps are registered instead.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from .model import (
    Actor,
    BehaviorEvent,
    BehaviorInvariant,
    BusinessRule,
    CanonicalModule,
    CanonicalSubmodule,
    ClassificationStatus,
    ConfidenceLevel,
    Dependency,
    Evidence,
    Gap,
    Integration,
    InterfaceContract,
    MigrationStatus,
    Warning,
)
from .parsers import ParsedDocument

INTAKE_VERSION = "1.0"

# ── Helpers ───────────────────────────────────────────────────────────────────

def _slugify(text: str) -> str:
    """Lowercase alphanumeric slug for use as an id."""
    text = unicodedata.normalize("NFKD", text)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "_", text.lower())
    return text.strip("_")[:64]


def _strip_numbering(title: str) -> str:
    """Remove leading '02-', '03-', '1.', etc. from a title string."""
    title = re.sub(r"^0[23]-", "", title)
    title = re.sub(r"^\d+\.\s*", "", title)
    return title.strip()


def _evidence(source: str, section_title: str, fragment: str,
               confidence: ConfidenceLevel = ConfidenceLevel.HIGH,
               inferred: bool = False) -> Evidence:
    return Evidence(
        source_file=source,
        section=section_title,
        fragment=fragment[:400],
        confidence=confidence,
        classification_status=ClassificationStatus.CLASSIFIED,
        is_inferred=inferred,
    )


def _is_placeholder(cell: str) -> bool:
    """A cell is a prompt template placeholder (not real content) if empty or
    entirely wrapped in square brackets, e.g. ``[e.g. percentage never …]``."""
    c = cell.strip()
    return not c or (c.startswith("[") and c.endswith("]"))


def _parse_md_table(content: str) -> Tuple[List[str], List[List[str]]]:
    """Return ``(headers, data_rows)`` of a markdown table.

    ``headers`` are the lowercased header cells (used to resolve columns by name
    instead of a fixed position). ``data_rows`` are lists of cell strings.

    Skips the ``|---|`` separator, tolerates surrounding prose, and drops rows
    whose cells are all empty or bracketed placeholders (the template example
    rows in the prompt). Never invents content: a row survives only if at least
    one cell carries real text.
    """
    pipe_lines = [ln.strip() for ln in content.splitlines() if ln.strip().startswith("|")]
    rows: List[List[str]] = []
    for ln in pipe_lines:
        # Separator row: only |, -, :, spaces.
        if re.fullmatch(r"[|\-:\s]+", ln):
            continue
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        rows.append(cells)
    if not rows:
        return [], []
    # First surviving row is the header.
    headers = [c.strip().lower() for c in rows[0]]
    data = [r for r in rows[1:] if any(not _is_placeholder(c) for c in r)]
    return headers, data


def _col_index(headers: List[str], *keywords: str) -> int:
    """Index of the first header whose text contains any of ``keywords``.

    Column mapping is by header name so the extractor tolerates reordered or
    extra columns in the v3 spec tables. Returns -1 if no header matches; the
    caller supplies a positional fallback for the canonical layout.
    """
    for i, h in enumerate(headers):
        if any(k in h for k in keywords):
            return i
    return -1


def _cell(row: List[str], idx: int) -> str:
    return row[idx].strip() if 0 <= idx < len(row) else ""


def _first(idx: int, fallback: int) -> int:
    """Resolved header index, or the canonical-layout fallback if not found."""
    return idx if idx >= 0 else fallback


def _source_cell(row: List[str], i_source: int) -> str:
    """Source column by name, else the last column (its conventional position)."""
    cell = _cell(row, i_source) if i_source >= 0 else (row[-1] if row else "")
    return cell[:200]


# ── LegacyDocPrep fast-path extractor ─────────────────────────────────────────────

def _legacy_doc_prep_submodule(parsed: ParsedDocument, module_title: str) -> Optional[CanonicalSubmodule]:
    """Build a CanonicalSubmodule directly from a LegacyDocPrep 03-*.md."""
    path = Path(parsed.path)
    raw_title = path.stem          # e.g. "03-Application Logging"
    title = _strip_numbering(raw_title)
    sub_id = _slugify(title)
    codigo = sub_id.upper()[:32]

    description_parts: List[str] = []
    business_rules: List[BusinessRule] = []
    actors: List[Actor] = []
    integrations: List[Integration] = []
    dependencies: List[Dependency] = []
    events: List[BehaviorEvent] = []
    interfaces: List[InterfaceContract] = []
    invariants: List[BehaviorInvariant] = []
    evidence: List[Evidence] = []
    gaps: List[Gap] = []
    warnings: List[Warning] = []

    # Look for spec title in metadata
    spec_title = parsed.metadata.get("spec_title") or title

    for s in parsed.sections:
        t = s.get("title", "").strip()
        t_lower = t.lower()
        content = s.get("content", "").strip()
        if not content:
            continue

        ev = _evidence(parsed.path, t, content[:300])

        if t_lower in ("executive summary", "functional description", "1. executive summary"):
            description_parts.append(content[:600])
            evidence.append(ev)

        elif "business rule" in t_lower or "rule" in t_lower:
            for line in content.splitlines():
                line = line.strip("- •\t ").strip()
                if len(line) > 8:
                    rule_id = f"br_{sub_id}_{len(business_rules)+1:03d}"
                    business_rules.append(BusinessRule(
                        id=rule_id,
                        description=line[:300],
                        evidence=[_evidence(parsed.path, t, line)],
                    ))

        elif "actor" in t_lower or "role" in t_lower:
            for line in content.splitlines():
                line = line.strip("- •\t ").strip()
                if len(line) > 2:
                    actors.append(Actor(
                        name=line[:80],
                        evidence=[_evidence(parsed.path, t, line)],
                    ))

        elif "integration" in t_lower:
            for line in content.splitlines():
                line = line.strip("- •\t ").strip()
                if len(line) > 3:
                    integrations.append(Integration(
                        name=line[:80],
                        description=content[:200],
                        evidence=[_evidence(parsed.path, t, line)],
                    ))

        elif "dependenc" in t_lower:
            for line in content.splitlines():
                line = line.strip("- •\t ").strip()
                if len(line) > 3:
                    dependencies.append(Dependency(target=line[:80]))

        elif "gap" in t_lower or "pending" in t_lower or "missing" in t_lower:
            for i, line in enumerate(content.splitlines()):
                line = line.strip("- •\t ").strip()
                if len(line) > 5:
                    gaps.append(Gap(
                        id=f"gap_{sub_id}_{i+1:03d}",
                        description=line[:300],
                        severity="medium",
                        source_file=parsed.path,
                        affected_element=title,
                    ))

        elif "risk" in t_lower:
            for i, line in enumerate(content.splitlines()):
                line = line.strip("- •\t ").strip()
                if len(line) > 5:
                    warnings.append(Warning(
                        id=f"risk_{sub_id}_{i+1:03d}",
                        description=line[:300],
                        source_file=parsed.path,
                    ))

        elif "invoked logic" in t_lower:
            # §3 Events and Invoked Logic → control→effect map.
            headers, rows = _parse_md_table(content)
            i_trigger = _first(_col_index(headers, "trigger", "event"), 0)
            i_logic = _first(_col_index(headers, "invoked", "logic"), 3)
            i_effect = _first(_col_index(headers, "effect", "result", "output"), 4)
            i_source = _col_index(headers, "source")
            for row in rows:
                trigger = _cell(row, i_trigger)
                if _is_placeholder(trigger):
                    continue
                events.append(BehaviorEvent(
                    trigger=trigger[:200],
                    invoked_logic=_cell(row, i_logic)[:300],
                    effect=_cell(row, i_effect)[:300],
                    source=_source_cell(row, i_source),
                ))

        elif "interfaces and entry points" in t_lower or ("interface" in t_lower and "entry" in t_lower):
            # §4 Interfaces and Entry Points → endpoint/entry-point contract.
            headers, rows = _parse_md_table(content)
            i_id = _first(_col_index(headers, "identifier", "endpoint", "path", "entry"), 1)
            i_type = _first(_col_index(headers, "type"), 0)
            i_purpose = _first(_col_index(headers, "purpose", "description"), 2)
            i_source = _col_index(headers, "source")
            for row in rows:
                identifier = _cell(row, i_id) or _cell(row, 0)
                if _is_placeholder(identifier):
                    continue
                interfaces.append(InterfaceContract(
                    identifier=identifier[:200],
                    interface_type=_cell(row, i_type)[:80],
                    purpose=_cell(row, i_purpose)[:300],
                    source=_source_cell(row, i_source),
                ))

        elif "invariant" in t_lower:
            # §9.1 Invariants and Oracles → observable properties + oracle.
            headers, rows = _parse_md_table(content)
            i_desc = _first(_col_index(headers, "invariant"), 1)
            i_rule = _first(_col_index(headers, "rule", "algorithm", "value"), 2)
            i_oracle = _first(_col_index(headers, "oracle", "expected"), 4)
            i_source = _col_index(headers, "source")
            for row in rows:
                description = _cell(row, i_desc)
                if _is_placeholder(description):
                    continue
                invariants.append(BehaviorInvariant(
                    description=description[:300],
                    rule=_cell(row, i_rule)[:300],
                    oracle=_cell(row, i_oracle)[:300],
                    source=_source_cell(row, i_source),
                ))

        else:
            # Keep content as generic evidence
            evidence.append(ev)

    description = " ".join(description_parts) or f"Submodule {spec_title}"

    return CanonicalSubmodule(
        id=sub_id,
        title=spec_title,
        codigo=codigo,
        description=description,
        migration_status=MigrationStatus.MIGRATABLE,
        confidence=ConfidenceLevel.HIGH,
        classification_status=ClassificationStatus.CLASSIFIED,
        business_rules=business_rules,
        actors=actors,
        integrations=integrations,
        dependencies=dependencies,
        events=events,
        interfaces=interfaces,
        invariants=invariants,
        evidence=evidence,
        gaps=gaps,
        warnings=warnings,
        source_files=[parsed.path],
    )


# ── Generic Markdown / text extractor ────────────────────────────────────────

_MODULE_KEYWORDS = frozenset([
    "module", "módulo", "component", "componente", "subsystem", "subsistema",
    "layer", "capa", "system", "sistema", "service", "servicio", "domain", "dominio",
])

_SUBMODULE_KEYWORDS = frozenset([
    "submodule", "submódulo", "feature", "funcionalidad", "functionality",
    "process", "proceso", "use case", "caso de uso", "operation", "operación",
    "screen", "pantalla", "form", "formulario", "report", "informe", "batch",
])


def _looks_like_module_heading(title: str) -> bool:
    t = title.lower()
    return any(kw in t for kw in _MODULE_KEYWORDS)


def _looks_like_submodule_heading(title: str) -> bool:
    t = title.lower()
    return any(kw in t for kw in _SUBMODULE_KEYWORDS)


def _extract_generic(parsed: ParsedDocument) -> Tuple[List[CanonicalModule], List[Evidence], List[Gap]]:
    """
    Heuristic extraction from generic Markdown/text.

    Strategy:
    - H1 headings → candidate module names
    - H2/H3 headings → candidate submodule names (grouped under closest H1)
    - Document title → project name if detectable
    - All content → evidence for the nearest heading
    """
    modules: List[CanonicalModule] = []
    global_evidence: List[Evidence] = []
    global_gaps: List[Gap] = []

    current_module: Optional[CanonicalModule] = None
    current_sub: Optional[CanonicalSubmodule] = None
    doc_name = Path(parsed.path).stem

    for s in parsed.sections:
        level = s.get("level", 0)
        title = s.get("title", "").strip()
        content = s.get("content", "").strip()
        clean_title = _strip_numbering(title)

        if not clean_title and not content:
            continue

        ev = Evidence(
            source_file=parsed.path,
            section=title,
            fragment=content[:300],
            confidence=ConfidenceLevel.MEDIUM,
            classification_status=ClassificationStatus.CLASSIFIED,
            is_inferred=True,
        )

        # Level 1 or a heading that looks like a module
        if level == 1 or (level == 0 and _looks_like_module_heading(clean_title)):
            mod_id = _slugify(clean_title or doc_name)
            current_module = CanonicalModule(
                id=mod_id,
                title=clean_title or doc_name,
                description=content[:400] if content else "",
                confidence=ConfidenceLevel.MEDIUM,
                classification_status=ClassificationStatus.CLASSIFIED,
                source_files=[parsed.path],
                evidence=[ev] if content else [],
            )
            current_sub = None
            modules.append(current_module)

        elif level in (2, 3) and current_module is not None:
            sub_id = _slugify(clean_title)
            current_sub = CanonicalSubmodule(
                id=sub_id,
                title=clean_title,
                codigo=sub_id.upper()[:32],
                description=content[:400] if content else "",
                confidence=ConfidenceLevel.MEDIUM,
                classification_status=ClassificationStatus.CLASSIFIED if clean_title else ClassificationStatus.UNCLASSIFIED,
                source_files=[parsed.path],
                evidence=[ev] if content else [],
            )
            current_module.submodules.append(current_sub)

        elif content:
            # Flat content with no clear heading → attach to current sub or module
            if current_sub is not None:
                current_sub.evidence.append(ev)
                current_sub.description = (current_sub.description or "") + " " + content[:200]
            elif current_module is not None:
                current_module.evidence.append(ev)
            else:
                # Completely unclassified — create a holding module if none exists
                if not modules:
                    mod_id = _slugify(doc_name)
                    current_module = CanonicalModule(
                        id=mod_id,
                        title=doc_name,
                        description="",
                        confidence=ConfidenceLevel.LOW,
                        classification_status=ClassificationStatus.UNCLASSIFIED,
                        source_files=[parsed.path],
                    )
                    modules.append(current_module)
                    global_gaps.append(Gap(
                        id=f"gap_no_structure_{mod_id}",
                        description=f"Document '{doc_name}' has no clear module/submodule structure; content collected under placeholder module.",
                        severity="medium",
                        source_file=parsed.path,
                        recommendation="Review and manually assign content to correct modules.",
                    ))
                current_module.evidence.append(ev)  # type: ignore[union-attr]

    # If no modules were found at all, flag it
    if not modules:
        global_gaps.append(Gap(
            id=f"gap_no_modules_{_slugify(doc_name)}",
            description=f"No modules or submodules could be identified in '{Path(parsed.path).name}'.",
            severity="high",
            source_file=parsed.path,
            recommendation="Check document structure or provide module/submodule headings.",
        ))

    return modules, global_evidence, global_gaps


# ── Public API ────────────────────────────────────────────────────────────────

@dataclass
class ExtractionResult:
    parsed: ParsedDocument
    modules: List[CanonicalModule] = field(default_factory=list)
    unclassified_evidence: List[Evidence] = field(default_factory=list)
    gaps: List[Gap] = field(default_factory=list)
    warnings: List[Warning] = field(default_factory=list)
    is_legacy_doc_prep_submodule: bool = False
    parent_module_name: str = ""     # populated for LegacyDocPrep 03-*.md files


def _detect_filesystem_structure(parsed_path: str) -> Optional[Tuple[str, str]]:
    """If path matches */documentation/<module_dir>/<file>.md return (module_dir, file_stem).

    This covers the common layout where every directory under input/documentation/
    is a module and every .md inside it is a submodule.  Files nested deeper than
    one level (module/sub/deep.md) fall back to generic extraction.
    """
    parts = Path(parsed_path).parts
    for i, part in enumerate(parts):
        if part == "documentation":
            remaining = parts[i + 1:]
            if len(remaining) == 2 and not remaining[0].startswith("."):
                module_name = remaining[0]
                submodule_stem = Path(remaining[1]).stem
                return module_name, submodule_stem
    return None


def _extract_as_filesystem_submodule(
    parsed: ParsedDocument,
    module_dir_name: str,
    submodule_stem: str,
) -> ExtractionResult:
    """Build a module/submodule pair purely from directory/filename context.

    The directory name becomes the module title; the file stem becomes the
    submodule title.  File content is captured as evidence and description.
    """
    mod_id = _slugify(module_dir_name)
    sub_id = _slugify(submodule_stem)

    evidence: List[Evidence] = []
    for s in parsed.sections:
        content = s.get("content", "").strip()
        if content:
            evidence.append(Evidence(
                source_file=parsed.path,
                section=s.get("title", "") or submodule_stem,
                fragment=content[:300],
                confidence=ConfidenceLevel.MEDIUM,
                classification_status=ClassificationStatus.CLASSIFIED,
            ))
    if not evidence and parsed.raw_text:
        evidence.append(Evidence(
            source_file=parsed.path,
            section=submodule_stem,
            fragment=parsed.raw_text[:300],
            confidence=ConfidenceLevel.MEDIUM,
            classification_status=ClassificationStatus.CLASSIFIED,
        ))

    description = (parsed.raw_text.strip()[:600]
                   if parsed.raw_text
                   else f"Submodule {submodule_stem}")

    sub = CanonicalSubmodule(
        id=sub_id,
        title=submodule_stem,
        codigo=sub_id.upper()[:32],
        description=description,
        confidence=ConfidenceLevel.MEDIUM,
        classification_status=ClassificationStatus.CLASSIFIED,
        evidence=evidence,
        source_files=[parsed.path],
    )
    mod = CanonicalModule(
        id=mod_id,
        title=module_dir_name,
        description="",
        confidence=ConfidenceLevel.MEDIUM,
        classification_status=ClassificationStatus.CLASSIFIED,
        submodules=[sub],
        source_files=[parsed.path],
    )
    return ExtractionResult(parsed=parsed, modules=[mod])


def extract(parsed: ParsedDocument) -> ExtractionResult:
    """Extract functional elements from a parsed document."""
    from .model import DocFormat  # avoid circular at module level

    if parsed.parse_error and not parsed.raw_text:
        return ExtractionResult(
            parsed=parsed,
            gaps=[Gap(
                id=f"gap_parse_error_{_slugify(parsed.path)}",
                description=f"Parse error in '{parsed.path}': {parsed.parse_error}",
                severity="high",
                source_file=parsed.path,
            )],
        )

    if not parsed.raw_text.strip():
        return ExtractionResult(
            parsed=parsed,
            gaps=[Gap(
                id=f"gap_empty_{_slugify(parsed.path)}",
                description=f"Document '{parsed.path}' is empty.",
                severity="medium",
                source_file=parsed.path,
            )],
        )

    if parsed.format == DocFormat.LEGACY_DOC_PREP_STRUCTURED:
        path = Path(parsed.path)
        parent_module_name = path.parent.name
        sub = _legacy_doc_prep_submodule(parsed, parent_module_name)
        return ExtractionResult(
            parsed=parsed,
            modules=[],
            is_legacy_doc_prep_submodule=True,
            parent_module_name=parent_module_name,
            gaps=sub.gaps if sub else [],
            warnings=sub.warnings if sub else [],
        ) if sub is None else ExtractionResult(
            parsed=parsed,
            is_legacy_doc_prep_submodule=True,
            parent_module_name=parent_module_name,
            modules=[CanonicalModule(
                id=_slugify(parent_module_name),
                title=_strip_numbering(parent_module_name),
                description="",
                submodules=[sub],
                source_files=[parsed.path],
            )],
        )

    # Use filesystem structure (directory = module, file = submodule) when detected.
    # This is the primary path for docs laid out as input/documentation/<Module>/<Sub>.md.
    fs = _detect_filesystem_structure(parsed.path)
    if fs is not None:
        module_dir, submodule_stem = fs
        return _extract_as_filesystem_submodule(parsed, module_dir, submodule_stem)

    mods, ev, gaps = _extract_generic(parsed)
    return ExtractionResult(parsed=parsed, modules=mods, unclassified_evidence=ev, gaps=gaps)
