"""
migration_context.py — Persists the documentation strategy context for a migration run.

Written to pre-migration/migration-context.json before the first workflow
agent runs. Locked once generation starts, with no automatic overwrite after that.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

_CONTEXT_FILENAME = "migration-context.json"
_CONTEXT_VERSION = "1.0"

STRATEGY_EXISTING_DOCUMENTATION = "EXISTING_DOCUMENTATION"
STRATEGY_LEGACY_DOC_PREP = "LEGACY_DOC_PREP"


@dataclass
class MigrationContext:
    schema_version: str = _CONTEXT_VERSION
    project_name: str = ""
    strategy: str = ""          # EXISTING_DOCUMENTATION | LEGACY_DOC_PREP
    strategy_locked_at: str = ""
    modules: List[str] = field(default_factory=list)
    submodules_by_module: Dict[str, List[str]] = field(default_factory=dict)
    viability_level: str = ""
    source_documents: List[str] = field(default_factory=list)
    legacy_code_path: str = ""
    analysis_date: str = ""
    context_hash: str = ""
    output_path: str = "output/generated"
    run_id: str = ""
    is_locked: bool = False
    warnings: List[str] = field(default_factory=list)
    gaps: List[str] = field(default_factory=list)


def _context_path(project_root: Path) -> Path:
    return project_root / "pre-migration" / _CONTEXT_FILENAME


def _compute_hash(ctx: MigrationContext) -> str:
    payload = json.dumps({
        "strategy": ctx.strategy,
        "modules": sorted(ctx.modules),
        "source_documents": sorted(ctx.source_documents),
        "project_name": ctx.project_name,
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def save_context(context: MigrationContext, project_root: Path) -> None:
    """Persist context to disk.  Does NOT overwrite a locked context."""
    ctx_path = _context_path(project_root)
    existing = load_context(project_root)
    if existing and existing.is_locked:
        return  # locked contexts are immutable
    ctx_path.parent.mkdir(parents=True, exist_ok=True)
    context.context_hash = _compute_hash(context)
    if not context.analysis_date:
        context.analysis_date = datetime.now(timezone.utc).isoformat()
    ctx_path.write_text(
        json.dumps(asdict(context), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_context(project_root: Path) -> Optional[MigrationContext]:
    """Load context from disk.  Returns None if absent or corrupt."""
    ctx_path = _context_path(project_root)
    if not ctx_path.exists():
        return None
    try:
        data = json.loads(ctx_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    ctx = MigrationContext()
    for fname in asdict(ctx):
        if fname in data:
            setattr(ctx, fname, data[fname])
    return ctx


def lock_context(project_root: Path) -> None:
    """Mark the context as locked — call just before the first workflow agent starts."""
    ctx = load_context(project_root)
    if ctx is None or ctx.is_locked:
        return
    ctx.is_locked = True
    ctx.strategy_locked_at = datetime.now(timezone.utc).isoformat()
    ctx_path = _context_path(project_root)
    ctx_path.write_text(
        json.dumps(asdict(ctx), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def context_exists(project_root: Path) -> bool:
    return _context_path(project_root).exists()


def context_from_intake(intake_result: object, project_root: Path) -> MigrationContext:
    """Build a MigrationContext from a doc_intake IntakeResult."""
    model = getattr(intake_result, "model", None)
    ctx = MigrationContext(
        project_name=getattr(model, "project_name", "") if model else "",
        strategy=STRATEGY_EXISTING_DOCUMENTATION,
        analysis_date=datetime.now(timezone.utc).isoformat(),
        viability_level=getattr(intake_result, "viability_level", ""),
        output_path="output/generated",
        warnings=list(getattr(intake_result, "warnings", [])),
    )
    if model:
        ctx.modules = [
            getattr(m, "launcher_dir_name", None) or getattr(m, "title", "")
            for m in getattr(model, "modules", [])
        ]
        ctx.submodules_by_module = {
            (getattr(m, "launcher_dir_name", None) or getattr(m, "title", "")): [
                getattr(s, "title", "") for s in getattr(m, "submodules", [])
            ]
            for m in getattr(model, "modules", [])
        }
        hashes = getattr(model, "input_hashes", None) or {}
        ctx.source_documents = list(hashes.keys())
        global_gaps = getattr(model, "global_gaps", []) or []
        ctx.gaps = [getattr(g, "description", str(g)) for g in global_gaps[:10]]
    ctx.run_id = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return ctx


def context_from_legacy_doc_prep(
    legacy_doc_prep_result: object,
    intake_result: object,
    legacy_code_path: str,
    project_root: Path,
) -> MigrationContext:
    """Build a MigrationContext when the strategy was LEGACY_DOC_PREP."""
    ctx = context_from_intake(intake_result, project_root)
    ctx.strategy = STRATEGY_LEGACY_DOC_PREP
    ctx.legacy_code_path = legacy_code_path
    return ctx
