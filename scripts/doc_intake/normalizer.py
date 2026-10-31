"""
normalizer.py — Semantic normalisation of extracted elements.

Merges ExtractionResult objects from multiple documents into a single
CanonicalModel.  Responsibilities:
  - Merge modules with the same identity (by slug)
  - Deduplicate submodules within a module
  - Detect duplicate/conflicting evidence across documents
  - Preserve ALL original content (never silently discard)
  - Mark low-confidence or ambiguous elements
  - Maintain transformation log
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from typing import Dict, List, Set, Tuple

from .extractor import INTAKE_VERSION, ExtractionResult
from .model import (
    CANONICAL_MODEL_SCHEMA_VERSION,
    CanonicalModel,
    CanonicalModule,
    CanonicalSubmodule,
    ConfidenceLevel,
    DocumentInventory,
    Gap,
    MigrationStatus,
    Warning,
)

# ── Identity helpers ──────────────────────────────────────────────────────────

def _normalise_title(title: str) -> str:
    """Canonical key for comparing module/submodule titles."""
    t = unicodedata.normalize("NFKD", title)
    t = t.encode("ascii", "ignore").decode("ascii")
    t = re.sub(r"[^a-z0-9]+", " ", t.lower())
    t = re.sub(r"\b(the|a|an|de|del|la|los|las|el|en|y|e)\b", "", t)
    return t.strip()


def _similarity(a: str, b: str) -> float:
    """Token-overlap Jaccard similarity in [0, 1]."""
    ta = set(_normalise_title(a).split())
    tb = set(_normalise_title(b).split())
    if not ta and not tb:
        return 1.0
    return len(ta & tb) / len(ta | tb)


def _find_or_create_module(
    modules: List[CanonicalModule],
    candidate: CanonicalModule,
    threshold: float = 0.55,
) -> Tuple[CanonicalModule, bool]:
    """Return (existing_module, was_found).  Creates new one if not found."""
    for m in modules:
        if m.id == candidate.id or _similarity(m.title, candidate.title) >= threshold:
            return m, True
    modules.append(candidate)
    return candidate, False


def _find_or_create_submodule(
    submodules: List[CanonicalSubmodule],
    candidate: CanonicalSubmodule,
    threshold: float = 0.60,
) -> Tuple[CanonicalSubmodule, bool]:
    for s in submodules:
        if s.id == candidate.id or _similarity(s.title, candidate.title) >= threshold:
            return s, True
    submodules.append(candidate)
    return candidate, False


def _merge_submodule(target: CanonicalSubmodule, source: CanonicalSubmodule) -> None:
    """Merge source into target, flagging potential contradictions."""
    # Merge evidence (skip exact-fragment duplicates)
    existing_fragments: Set[str] = {e.fragment for e in target.evidence}
    for ev in source.evidence:
        if ev.fragment not in existing_fragments:
            target.evidence.append(ev)
            existing_fragments.add(ev.fragment)

    # Merge business rules (by description similarity)
    existing_rules = {_normalise_title(r.description) for r in target.business_rules}
    for rule in source.business_rules:
        if _normalise_title(rule.description) not in existing_rules:
            target.business_rules.append(rule)
            existing_rules.add(_normalise_title(rule.description))

    # Merge actors
    existing_actors = {a.name.lower() for a in target.actors}
    for actor in source.actors:
        if actor.name.lower() not in existing_actors:
            target.actors.append(actor)
            existing_actors.add(actor.name.lower())

    # Merge descriptions (concatenate if different)
    if source.description and source.description not in (target.description or ""):
        target.description = ((target.description or "") + " " + source.description).strip()

    # Merge source files
    for sf in source.source_files:
        if sf not in target.source_files:
            target.source_files.append(sf)

    # Merge gaps and warnings
    existing_gap_ids = {g.id for g in target.gaps}
    for g in source.gaps:
        if g.id not in existing_gap_ids:
            target.gaps.append(g)
            existing_gap_ids.add(g.id)

    # Merge behavior signals (dedupe by natural key)
    existing_events = {e.trigger.lower() for e in target.events}
    for ev in source.events:
        if ev.trigger.lower() not in existing_events:
            target.events.append(ev)
            existing_events.add(ev.trigger.lower())
    existing_ifaces = {i.identifier.lower() for i in target.interfaces}
    for iface in source.interfaces:
        if iface.identifier.lower() not in existing_ifaces:
            target.interfaces.append(iface)
            existing_ifaces.add(iface.identifier.lower())
    existing_invs = {_normalise_title(i.description) for i in target.invariants}
    for inv in source.invariants:
        if _normalise_title(inv.description) not in existing_invs:
            target.invariants.append(inv)
            existing_invs.add(_normalise_title(inv.description))

    # Downgrade confidence if sources disagree on migration_status
    if source.migration_status != MigrationStatus.MIGRATABLE and target.migration_status == MigrationStatus.MIGRATABLE:
        target.migration_status = source.migration_status

    # Lower confidence when merging from a second source
    if target.confidence == ConfidenceLevel.HIGH:
        target.confidence = ConfidenceLevel.MEDIUM


def _log_entry(action: str, detail: str) -> dict:
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "detail": detail,
    }


# ── Main normalisation ────────────────────────────────────────────────────────

def normalise(
    results: List[ExtractionResult],
    inventory: DocumentInventory,
    project_name: str = "",
) -> CanonicalModel:
    """
    Merge all ExtractionResult objects into a single CanonicalModel.

    For LegacyDocPrep sources: modules come from the 02-* directory names;
    submodules from the 03-*.md files inside each.

    For generic sources: modules/submodules are extracted heuristically
    and merged by title similarity.
    """
    now = datetime.now(timezone.utc).isoformat()
    modules: List[CanonicalModule] = []
    global_gaps: List[Gap] = []
    global_warnings: List[Warning] = []
    unclassified: List[dict] = []
    transformation_log: List[dict] = []
    input_hashes: Dict[str, str] = {}
    is_legacy_doc_prep = False

    # Collect hashes from inventory
    for doc in inventory.documents:
        if doc.sha256:
            input_hashes[doc.path] = doc.sha256

    # Two-pass: first accumulate LegacyDocPrep results (higher confidence),
    # then generic results
    legacy_doc_prep_results = [r for r in results if r.is_legacy_doc_prep_submodule]
    generic_results = [r for r in results if not r.is_legacy_doc_prep_submodule]

    if legacy_doc_prep_results:
        is_legacy_doc_prep = True
        transformation_log.append(_log_entry(
            "source_detected",
            f"LegacyDocPrep-structured source detected ({len(legacy_doc_prep_results)} submodule specs).",
        ))

    # ── LegacyDocPrep pass ─────────────────────────────────────────────────────────
    for result in legacy_doc_prep_results:
        for ext_module in result.modules:
            # ext_module has exactly one submodule (the 03-*.md file)
            target_module, found = _find_or_create_module(modules, ext_module)
            if not found:
                transformation_log.append(_log_entry(
                    "module_created",
                    f"Module '{ext_module.title}' created from LegacyDocPrep structure.",
                ))
            for sub in ext_module.submodules:
                target_sub, sub_found = _find_or_create_submodule(target_module.submodules, sub)
                if sub_found:
                    _merge_submodule(target_sub, sub)
                    transformation_log.append(_log_entry(
                        "submodule_merged",
                        f"Submodule '{sub.title}' merged into existing entry in module '{target_module.title}'.",
                    ))
                else:
                    transformation_log.append(_log_entry(
                        "submodule_created",
                        f"Submodule '{sub.title}' created in module '{target_module.title}'.",
                    ))
        global_gaps.extend(result.gaps)
        global_warnings.extend(result.warnings)

    # ── Generic pass ──────────────────────────────────────────────────────────
    for result in generic_results:
        for ext_module in result.modules:
            target_module, found = _find_or_create_module(modules, ext_module, threshold=0.50)
            if not found:
                transformation_log.append(_log_entry(
                    "module_created",
                    f"Module '{ext_module.title}' created from generic extraction (medium confidence).",
                ))
            else:
                # Merge module-level evidence
                for ev in ext_module.evidence:
                    target_module.evidence.append(ev)
                for sf in ext_module.source_files:
                    if sf not in target_module.source_files:
                        target_module.source_files.append(sf)

            for sub in ext_module.submodules:
                target_sub, sub_found = _find_or_create_submodule(target_module.submodules, sub, threshold=0.50)
                if sub_found:
                    _merge_submodule(target_sub, sub)
                else:
                    transformation_log.append(_log_entry(
                        "submodule_created",
                        f"Submodule '{sub.title}' created in module '{target_module.title}' from generic extraction.",
                    ))

        # Collect unclassified evidence
        for ev in result.unclassified_evidence:
            unclassified.append({
                "source_file": ev.source_file,
                "section": ev.section,
                "fragment": ev.fragment,
                "reason": "no_module_identified",
            })

        global_gaps.extend(result.gaps)
        global_warnings.extend(result.warnings)

    # ── Assign directory names ──────────────────────────────────────────────
    _assign_launcher_names(modules, is_legacy_doc_prep)

    # ── Flag low-submodule modules ────────────────────────────────────────────
    for mod in modules:
        if not mod.submodules:
            global_warnings.append(Warning(
                id=f"warn_no_submodules_{mod.id}",
                description=f"Module '{mod.title}' has no submodules; it will appear in the dashboard as a single entry.",
                severity="low",
            ))

    pname = project_name or _infer_project_name(modules, inventory)

    return CanonicalModel(
        schema_version=CANONICAL_MODEL_SCHEMA_VERSION,
        project_name=pname,
        source_description="LegacyDocPrep" if is_legacy_doc_prep else "generic",
        generated_at=now,
        intake_version=INTAKE_VERSION,
        modules=modules,
        unclassified_elements=unclassified,
        global_gaps=global_gaps,
        global_warnings=global_warnings,
        transformation_log=transformation_log,
        inventory=inventory,
        input_hashes=input_hashes,
        is_legacy_doc_prep_source=is_legacy_doc_prep,
    )


def _assign_launcher_names(modules: List[CanonicalModule], is_legacy_doc_prep: bool) -> None:
    """Set launcher_dir_name on each module.

    For LegacyDocPrep sources, preserve the actual directory name (e.g. "02-Auth" or "Auth").
    For generic sources, use the module title as-is (no forced prefix).
    """
    seen: Set[str] = set()
    for i, mod in enumerate(modules):
        if is_legacy_doc_prep and mod.source_files:
            from pathlib import Path as _Path
            src = _Path(mod.source_files[0])
            # The parent directory of the spec file IS the module directory
            parent = src.parent
            if parent.name and parent.name != "documentation":
                mod.launcher_dir_name = parent.name
            else:
                mod.launcher_dir_name = _make_launcher_dir_name(mod.title, seen)
        else:
            mod.launcher_dir_name = _make_launcher_dir_name(mod.title, seen)
        seen.add(mod.launcher_dir_name)


def _make_launcher_dir_name(title: str, seen: Set[str]) -> str:
    """Derive a directory name from a module title without forcing a prefix."""
    # Strip leading numbering if present (e.g. "02-Auth" → "Auth", "1. Auth" → "Auth")
    clean = re.sub(r"^0\d-", "", title)
    clean = re.sub(r"^\d+\.\s*", "", clean).strip()
    base = clean or title
    candidate = base
    suffix = 2
    while candidate in seen:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _infer_project_name(modules: List[CanonicalModule], inventory: DocumentInventory) -> str:
    if modules:
        return modules[0].title
    return "Unknown Project"
