"""
store.py — Persistence and idempotency helpers.

Checks whether re-processing is needed by comparing current input hashes
against the previously-stored canonical model.  Loads/saves the canonical
model from pre-migration/documentation-index/canonical-model.json.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any, Dict, Optional

_INTAKE_DIR = Path("pre-migration") / "documentation-index"
_MODEL_FILE = "canonical-model.json"


class _Encoder(json.JSONEncoder):
    def default(self, obj: Any) -> Any:
        if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
            return dataclasses.asdict(obj)
        if hasattr(obj, "value"):
            return obj.value
        return super().default(obj)


def intake_dir(project_root: Path) -> Path:
    return project_root / _INTAKE_DIR


def canonical_model_path(project_root: Path) -> Path:
    return intake_dir(project_root) / _MODEL_FILE


def load_stored_model(project_root: Path) -> Optional[Dict[str, Any]]:
    path = canonical_model_path(project_root)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def stored_input_hashes(project_root: Path) -> Dict[str, str]:
    data = load_stored_model(project_root)
    if data is None:
        return {}
    return data.get("input_hashes") or {}


def needs_reprocessing(current_hashes: Dict[str, str], project_root: Path) -> bool:
    """Return True when any input file changed or the model doesn't exist."""
    stored = stored_input_hashes(project_root)
    if not stored:
        return True
    if set(current_hashes.keys()) != set(stored.keys()):
        return True
    return any(current_hashes[k] != stored.get(k) for k in current_hashes)


def viability_level(project_root: Path) -> Optional[str]:
    """Return the stored viability level string, or None if not available."""
    data = load_stored_model(project_root)
    if data is None:
        return None
    v = data.get("viability")
    if isinstance(v, dict):
        return v.get("level")
    return None
