"""
artifact_gen.py — Generate engine-compatible artifacts from the canonical model.

Two responsibilities:
  1. Write the canonical model and supporting files to pre-migration/documentation-index/.
  2. Preserve engine metadata without writing normalized files into input/**.

The engine discovers the real files supplied under input/documentation/.
Generic sources  : generate them via a Legacy Adapter so the engine needs
                   zero changes.

The legacy adapter output is NOT the new source of truth — canonical-model.json is.
"""
from __future__ import annotations

import dataclasses
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from .model import (
    CanonicalModel,
    CanonicalModule,
    CanonicalSubmodule,
    Dependency,
)

_PRE_MIGRATION_DIR_NAME = "pre-migration"
_INTAKE_DIR_NAME = "documentation-index"
_INPUT_DOCS_DIR = "input/documentation"


# ── JSON serialisation ────────────────────────────────────────────────────────

class _Encoder(json.JSONEncoder):
    def default(self, obj: Any) -> Any:
        if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
            return dataclasses.asdict(obj)
        if hasattr(obj, "value"):        # Enum
            return obj.value
        return super().default(obj)


def _dump(obj: Any) -> str:
    return json.dumps(obj, cls=_Encoder, ensure_ascii=False, indent=2)


# ── Workspace artefacts ───────────────────────────────────────────────────────

def write_workspace_artefacts(model: CanonicalModel, project_root: Path) -> Path:
    """Persist derived documentation metadata under pre-migration/."""
    intake_dir = project_root / _PRE_MIGRATION_DIR_NAME / _INTAKE_DIR_NAME
    intake_dir.mkdir(parents=True, exist_ok=True)

    # Canonical model
    _write(intake_dir / "canonical-model.json", _dump(model))

    # Schema (simplified)
    _write(intake_dir / "canonical-model.schema.json", _dump(_schema()))

    # Inventory
    if model.inventory:
        _write(intake_dir / "inventory.json", _dump(model.inventory))

    # Viability report
    if model.viability:
        _write(intake_dir / "viability-report.json", _dump(model.viability))

    # Gaps
    all_gaps = list(model.global_gaps)
    for mod in model.modules:
        all_gaps.extend(mod.gaps)
        for sub in mod.submodules:
            all_gaps.extend(sub.gaps)
    _write(intake_dir / "gaps.json", _dump(all_gaps))

    # Warnings
    all_warnings = list(model.global_warnings)
    for mod in model.modules:
        all_warnings.extend(mod.warnings)
        for sub in mod.submodules:
            all_warnings.extend(sub.warnings)
    _write(intake_dir / "warnings.json", _dump(all_warnings))

    # Transformation log
    _write(intake_dir / "transformation-log.json", _dump(model.transformation_log))

    # Unclassified elements
    _write(intake_dir / "unclassified.json", _dump(model.unclassified_elements))

    # Launcher index (what the engine will discover)
    launcher_dir = intake_dir / "launcher"
    launcher_dir.mkdir(exist_ok=True)
    _write(launcher_dir / "modules-index.json", _dump(_launcher_index(model)))

    # Recommended migration order. This is advisory only; the engine keeps
    # manual module/submodule selection enabled.
    _write(intake_dir / "migration-order.json", _dump(_migration_order(model)))

    return intake_dir


def _write(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def _schema() -> dict:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "MigraT AI Canonical Documentation Model",
        "version": "1.0",
        "description": "Schema for canonical-model.json produced by doc_intake.",
        "type": "object",
        "required": ["schema_version", "project_name", "modules"],
        "properties": {
            "schema_version": {"type": "string"},
            "project_name": {"type": "string"},
            "is_legacy_doc_prep_source": {"type": "boolean"},
            "modules": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["id", "title", "submodules"],
                }
            }
        }
    }


def _launcher_index(model: CanonicalModel) -> dict:
    source_type = "legacy_doc_prep" if model.is_legacy_doc_prep_source else "documentation_index"
    return {
        "schema_version": "1.0",
        "generated_at": model.generated_at,
        "project_name": model.project_name,
        "source_type": source_type,
        "input_mode": "DOCUMENTATION",
        "source_roots": ["input/documentation"],
        "indexable_roots": ["input/documentation"],
        "spec_root": "input/documentation",
        "is_legacy_doc_prep_source": model.is_legacy_doc_prep_source,
        "viability": model.viability.level.value if model.viability else "UNKNOWN",
        "recommended_order": {
            "source_file": "../migration-order.json",
            "mandatory": False,
            "manual_selection_allowed": True,
        },
        "modules": [
            {
                "id": mod.id,
                "title": mod.title,
                "launcher_dir_name": mod.launcher_dir_name,
                "submodule_count": len(mod.submodules),
                "source_files": sorted({source for sub in mod.submodules for source in sub.source_files}),
                "gaps": [dataclasses.asdict(gap) if dataclasses.is_dataclass(gap) else gap for gap in mod.gaps],
                "recommended_order": _module_order_rank(model, mod),
                "order_reason": _module_order_reason(mod),
                "submodules": [
                    {
                        "id": sub.id,
                        "title": sub.title,
                        "migration_status": sub.migration_status.value,
                        "mock_reason": sub.mock_reason,
                        "source_files": list(sub.source_files),
                        "spec_path": sub.normalised_spec_path or (sub.source_files[0] if sub.source_files else ""),
                        "gaps": [dataclasses.asdict(gap) if dataclasses.is_dataclass(gap) else gap for gap in sub.gaps],
                        "recommended_order": _submodule_order_rank(mod, sub),
                        "order_reason": _submodule_order_reason(sub),
                    }
                    for sub in mod.submodules
                ],
            }
            for mod in model.modules
        ],
    }


# ── Recommended migration order ──────────────────────────────────────────────

_MODULE_PRIORITY_RULES: List[tuple[int, tuple[str, ...], str]] = [
    (0, ("database", "data access", "domain object", "core application", "infrastructure", "configuration", "security"), "foundation/data/infrastructure first"),
    (1, ("web service", "external integration", "integration", "api", "contract"), "integration contracts before consumers"),
    (2, ("batch", "scheduled", "process"), "backend/background processing before dependent UI"),
    (3, ("document", "portal", "frontend", "web ui", "screen", "form"), "functional UI and workflows after foundations"),
    (4, ("report", "statistics", "tariff", "export", "pdf", "excel"), "reporting/analytics after core data is available"),
]

_SUBMODULE_PRIORITY_RULES: List[tuple[int, tuple[str, ...], str]] = [
    (0, ("schema", "database", "ddl", "entity", "model", "domain", "configuration", "setup", "security", "authentication"), "foundational setup/data model first"),
    (1, ("api", "service", "integration", "contract", "authorization", "session"), "service contracts and integrations before consumers"),
    (2, ("create", "alta", "update", "modify", "search", "list", "workflow", "process", "management"), "core business workflow"),
    (3, ("document", "upload", "download", "file", "notification", "mail"), "supporting document/notification flow"),
    (4, ("report", "statistic", "tariff", "export", "pdf", "excel", "print"), "reporting/export after core workflow"),
]


def _norm(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


def _dependency_targets(values: List[Dependency]) -> List[str]:
    return [_norm(dep.target) for dep in values if getattr(dep, "target", "")]


def _priority(title: str, rules: List[tuple[int, tuple[str, ...], str]]) -> tuple[int, str]:
    value = _norm(title)
    for score, keywords, reason in rules:
        if any(keyword in value for keyword in keywords):
            return score, reason
    return 5, "documentation order/name fallback"


def _module_dependency_edges(model: CanonicalModel) -> Dict[str, set[str]]:
    lookup: Dict[str, str] = {}
    for mod in model.modules:
        lookup[_norm(mod.title)] = mod.id
        if mod.launcher_dir_name:
            lookup[_norm(mod.launcher_dir_name)] = mod.id
    edges: Dict[str, set[str]] = {mod.id: set() for mod in model.modules}
    for mod in model.modules:
        targets = _dependency_targets(mod.dependencies)
        for sub in mod.submodules:
            targets.extend(_dependency_targets(sub.dependencies))
        for target in targets:
            dep_id = lookup.get(target)
            if dep_id and dep_id != mod.id:
                edges[mod.id].add(dep_id)
    return edges


def _ordered_modules(model: CanonicalModel) -> List[CanonicalModule]:
    original = {mod.id: index for index, mod in enumerate(model.modules)}
    priority = {mod.id: _priority(mod.title, _MODULE_PRIORITY_RULES)[0] for mod in model.modules}
    edges = _module_dependency_edges(model)
    pending = {mod.id: mod for mod in model.modules}
    ordered: List[CanonicalModule] = []
    while pending:
        pending_ids = set(pending.keys())
        ready = [mod for mod_id, mod in pending.items() if not (edges.get(mod_id, set()) & pending_ids)]
        if not ready:
            ready = list(pending.values())
        ready.sort(key=lambda mod: (priority[mod.id], original[mod.id], mod.title.lower()))
        chosen = ready[0]
        ordered.append(chosen)
        pending.pop(chosen.id, None)
    return ordered


def _ordered_submodules(mod: CanonicalModule) -> List[CanonicalSubmodule]:
    original = {sub.id: index for index, sub in enumerate(mod.submodules)}
    priority = {sub.id: _priority(sub.title, _SUBMODULE_PRIORITY_RULES)[0] for sub in mod.submodules}
    title_lookup = {_norm(sub.title): sub.id for sub in mod.submodules}
    edges: Dict[str, set[str]] = {sub.id: set() for sub in mod.submodules}
    for sub in mod.submodules:
        for target in _dependency_targets(sub.dependencies):
            dep_id = title_lookup.get(target)
            if dep_id and dep_id != sub.id:
                edges[sub.id].add(dep_id)
    pending = {sub.id: sub for sub in mod.submodules}
    ordered: List[CanonicalSubmodule] = []
    while pending:
        pending_ids = set(pending.keys())
        ready = [sub for sub_id, sub in pending.items() if not (edges.get(sub_id, set()) & pending_ids)]
        if not ready:
            ready = list(pending.values())
        ready.sort(key=lambda sub: (priority[sub.id], original[sub.id], sub.title.lower()))
        chosen = ready[0]
        ordered.append(chosen)
        pending.pop(chosen.id, None)
    return ordered


def _module_order_rank(model: CanonicalModel, mod: CanonicalModule) -> int:
    for index, item in enumerate(_ordered_modules(model), start=1):
        if item.id == mod.id:
            return index
    return 0


def _submodule_order_rank(mod: CanonicalModule, sub: CanonicalSubmodule) -> int:
    for index, item in enumerate(_ordered_submodules(mod), start=1):
        if item.id == sub.id:
            return index
    return 0


def _module_order_reason(mod: CanonicalModule) -> str:
    return _priority(mod.title, _MODULE_PRIORITY_RULES)[1]


def _submodule_order_reason(sub: CanonicalSubmodule) -> str:
    return _priority(sub.title, _SUBMODULE_PRIORITY_RULES)[1]


def _migration_order(model: CanonicalModel) -> dict:
    ordered_modules = _ordered_modules(model)
    has_dependencies = any(
        mod.dependencies or any(sub.dependencies for sub in mod.submodules)
        for mod in model.modules
    )
    flat: List[dict] = []
    sequence = 1
    modules: List[dict] = []
    for module_order, mod in enumerate(ordered_modules, start=1):
        ordered_subs = _ordered_submodules(mod)
        submodules: List[dict] = []
        for sub_order, sub in enumerate(ordered_subs, start=1):
            item = {
                "sequence": sequence,
                "module_order": module_order,
                "submodule_order": sub_order,
                "module": mod.launcher_dir_name or mod.title,
                "module_title": mod.title,
                "submodule": sub.title,
                "source_files": sub.source_files,
                "migration_status": sub.migration_status.value,
                "reason": _submodule_order_reason(sub),
            }
            flat.append(item)
            submodules.append(item)
            sequence += 1
        modules.append({
            "order": module_order,
            "id": mod.id,
            "title": mod.title,
            "launcher_dir_name": mod.launcher_dir_name,
            "priority": _priority(mod.title, _MODULE_PRIORITY_RULES)[0],
            "reason": _module_order_reason(mod),
            "submodules": submodules,
        })
    return {
        "generated_at": model.generated_at,
        "project_name": model.project_name,
        "mandatory": False,
        "manual_selection_allowed": True,
        "confidence": "MEDIUM" if has_dependencies else "LOW",
        "source": "pre-migration documentation analysis",
        "notes": [
            "Advisory order only; the engine keeps manual module/submodule selection enabled.",
            "Order is derived from dependency hints when present, then stable documentation heuristics.",
        ],
        "modules": modules,
        "flat_submodules": flat,
    }


# ── Engine adapter metadata ───────────────────────────────────────────────

def generate_launcher_artefacts(model: CanonicalModel, project_root: Path) -> None:
    """Preserve engine metadata without writing to dynamic input roots.

    input/code, input/db and input/documentation are external, dynamic, read-only
    evidence roots. Older versions generated normalized 03-*.md files under
    input/documentation; the current workflow forbids that. The engine must
    discover the real files supplied under input/documentation, while doc_intake
    writes derived metadata only to pre-migration/documentation-index/.
    """
    for mod in model.modules:
        mod.launcher_dir_name = _safe_path_segment(
            mod.launcher_dir_name or mod.title,
            fallback="module",
        )
        for sub in mod.submodules:
            source = sub.source_files[0] if sub.source_files else ""
            sub.normalised_spec_path = source


def _render_spec(mod: CanonicalModule, sub: CanonicalSubmodule) -> str:
    """Render a 03-*.md spec file from the canonical submodule."""
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lines: List[str] = [
        f"# Functional Specification: {sub.title}",
        "",
        f"**Parent Module**: {mod.title} | **Date**: {date} | **generated_by**: doc_intake",
        f"**Confidence**: {sub.confidence.value} | **Source**: {', '.join(sub.source_files)}",
        "",
        "---",
        "",
        "## 1. Executive Summary",
        "",
        sub.description or f"Submodule {sub.title} of module {mod.title}.",
        "",
    ]

    if sub.business_rules:
        lines += ["## 2. Business Rules", ""]
        for rule in sub.business_rules:
            lines.append(f"- {rule.description}")
        lines.append("")

    if sub.actors:
        lines += ["## 3. Actors", ""]
        for actor in sub.actors:
            lines.append(f"- {actor.name}")
        lines.append("")

    if sub.integrations:
        lines += ["## 4. Integrations", ""]
        for intg in sub.integrations:
            lines.append(f"- {intg.name}: {intg.description}")
        lines.append("")

    if sub.dependencies:
        lines += ["## 5. Dependencies", ""]
        for dep in sub.dependencies:
            lines.append(f"- {dep.target}")
        lines.append("")

    if sub.evidence:
        lines += ["## 6. Evidence", ""]
        for ev in sub.evidence[:5]:    # cap to avoid huge files
            lines.append(f"> [{ev.source_file} § {ev.section}]")
            lines.append(f"> {ev.fragment[:200]}")
            lines.append("")

    if sub.gaps:
        lines += ["## 7. Gaps", ""]
        for gap in sub.gaps:
            lines.append(f"- [{gap.severity.upper()}] {gap.description}")
        lines.append("")

    # Frontend hint — required by analyst to determine assigned_agent
    lines += [
        "## Frontend",
        "",
        "No UI documented in source material." if not _has_ui_evidence(sub)
        else "Frontend interface documented in source material.",
        "",
    ]

    return "\n".join(lines)


def _has_ui_evidence(sub: CanonicalSubmodule) -> bool:
    combined = " ".join([
        sub.description or "",
        *[ev.fragment for ev in sub.evidence],
        *[r.description for r in sub.business_rules],
    ]).lower()
    return any(kw in combined for kw in (
        "screen", "pantalla", "form", "formulario", "ui", "interface",
        "button", "tab", "table", "grid", "component", "react",
    ))


def _write_submodulos_json(mod: CanonicalModule, mod_dir: Path) -> None:
    """Write the *-submodulos-json-extracted.json that _load_submodule_statuses() reads."""
    filename = f"{_safe_filename(mod.title)}-submodulos-json-extracted.json"
    data = {
        "submodules": [
            {
                "id": sub.id,
                "title": sub.title,
                "codigo": sub.codigo,
                "iterado": "0",
                "migration_status": sub.migration_status.value,
                "mock_reason": sub.mock_reason,
            }
            for sub in mod.submodules
        ],
        "metadata": {
            "total_modulos": len(mod.submodules),
            "generated_by": "doc_intake",
        },
    }
    path = mod_dir / filename
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _safe_filename(title: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_\-]", "_", title)[:50]


def _safe_path_segment(value: str, fallback: str) -> str:
    """Return a single filesystem path segment, preserving readable titles."""
    segment = re.sub(r"[\\/]+", " - ", value or "")
    segment = re.sub(r"[\x00-\x1f\x7f]+", " ", segment)
    segment = re.sub(r"\s+", " ", segment).strip().strip(".")
    return (segment or fallback)[:160]


def _unique_path_segment(base: str, seen: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in seen:
        candidate = f"{base}-{suffix}"
        suffix += 1
    seen.add(candidate)
    return candidate
