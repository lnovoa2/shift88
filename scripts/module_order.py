"""
module_order.py — Centralized module/submodule migration ordering.

Single source of truth for the ordering *process*: both running the LLM-based
ordering step and deciding the resulting execution order for modules and
submodules. The dashboard API (via ``MigrationCore``) and the CLI
consume this module through ``HeadlessMigrator`` so that the
order can never drift between entry points.

Ordering policy (single rule):

  1. DEFAULT — model reasoning. The LLM reasons over module/submodule titles
     following ``orchestration/skills/module-ordering-policy.yaml`` and writes
     ``pre-migration/documentation-index/migration-order.json`` with
     ``mandatory: true``. When present, that order is applied verbatim.

  2. SECONDARY / fallback — deterministic. When no mandatory LLM order exists,
     fall back to the configured order in ``project.config.json``
     (``migration.module_order``) and then to a lexicographic order of the
     on-disk directory/file names. This is always reproducible.
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from module_order_runner import (
        OrderingResult,
        resolve_analyst_runner_model,
        run_module_ordering,
    )
except ImportError:  # pragma: no cover - runner unavailable in constrained envs
    OrderingResult = None  # type: ignore[assignment,misc]
    resolve_analyst_runner_model = None  # type: ignore[assignment]
    run_module_ordering = None  # type: ignore[assignment]

ORDER_FILE_RELATIVE = Path("pre-migration") / "documentation-index" / "migration-order.json"
PROJECT_CONFIG_RELATIVE = Path("project.config.json")

_LEADING_NUMBER = re.compile(r"^\d+[.\-_ ]+\s*")


def identity(value: str) -> str:
    """Canonical identity key for comparing module/submodule names.

    Strips a leading numeric prefix (``02-``, ``03.``, ``1. ``) and an optional
    ``.md`` suffix, normalises accents away and keeps only lowercase
    alphanumeric tokens. Equivalent to ``HeadlessMigrator._identity``
    so lookups stay consistent.
    """
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = value.encode("ascii", "ignore").decode("ascii")
    if value.lower().endswith(".md"):
        value = value[:-3]
    value = _LEADING_NUMBER.sub("", value, count=1)
    return " ".join(re.findall(r"[a-z0-9]+", value.lower()))


def load_order_plan(project_root: Path) -> Optional[Dict[str, Any]]:
    """Load migration-order.json if present, else None."""
    path = project_root / ORDER_FILE_RELATIVE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _plan_mandatory(plan: Dict[str, Any]) -> bool:
    return plan.get("mandatory") is True


def load_configured_module_order(project_root: Path) -> List[str]:
    """Read the manual module order from project.config.json (migration.module_order)."""
    try:
        data = json.loads((project_root / PROJECT_CONFIG_RELATIVE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    migration = data.get("migration") or {}
    order = migration.get("module_order") or data.get("module_order") or []
    return [str(item) for item in order if str(item).strip()] if isinstance(order, list) else []


def _match_existing(name: str, existing: List[str], used: set) -> Optional[str]:
    if name in existing and name not in used:
        return name
    key = identity(name)
    for candidate in existing:
        if candidate not in used and identity(candidate) == key:
            return candidate
    return None


def _apply_named_order(existing: List[str], order: List[str]) -> List[str]:
    used: set = set()
    result: List[str] = []
    for name in order:
        match = _match_existing(name, existing, used)
        if match:
            result.append(match)
            used.add(match)
    result.extend(candidate for candidate in existing if candidate not in used)
    return result


def existing_module_dirs(docs_root: Path) -> List[str]:
    """Directories under input/documentation/, sorted (deterministic)."""
    if not docs_root.is_dir():
        return []
    return sorted(
        (entry.name for entry in docs_root.iterdir()
         if entry.is_dir() and not entry.name.startswith(".")),
        key=str,
    )


def ordered_module_dirs(project_root: Path, docs_root: Path) -> List[str]:
    """Return module directory names in execution order.

    DEFAULT: LLM order (migration-order.json with ``mandatory: true``).
    SECONDARY: configured order (project.config.json) then lexicographic.
    """
    existing = existing_module_dirs(docs_root)
    if not existing:
        return []
    plan = load_order_plan(project_root)
    if plan and _plan_mandatory(plan):
        order = [
            str(item.get("launcher_dir_name") or item.get("title") or "").strip()
            for item in (plan.get("modules") or [])
            if isinstance(item, dict)
        ]
        return _apply_named_order(existing, order)
    configured = load_configured_module_order(project_root)
    if configured:
        return _apply_named_order(existing, configured)
    return existing


def _submodule_stems_on_disk(module_dir: Path, module: str) -> List[str]:
    if not module_dir.is_dir():
        return []
    excluded = {module, f"{module}-submodulos-json-extracted"}
    stems = sorted(
        f.stem for f in module_dir.glob("*.md")
        if f.stem not in excluded and not f.stem.endswith("-submodulos-json-extracted")
    )
    if not stems:
        stems = sorted(
            f.stem for f in module_dir.glob("*.md")
            if not f.stem.endswith("-submodulos-json-extracted")
        )
    return stems


def _plan_submodule_names(plan: Dict[str, Any], module: str) -> List[str]:
    for item in plan.get("modules") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("launcher_dir_name") or item.get("title") or "").strip()
        if not name:
            continue
        if name == module or identity(name) == identity(module):
            subs = item.get("submodules")
            if not isinstance(subs, list):
                return []
            return [
                str(s.get("submodule") or "").strip()
                for s in subs
                if isinstance(s, dict) and str(s.get("submodule") or "").strip()
            ]
    return []


def ordered_submodule_stems(project_root: Path, docs_root: Path, module: str) -> List[str]:
    """Return submodule file stems (e.g. ``03-Gestión``) in execution order.

    DEFAULT: LLM submodule order. SECONDARY: lexicographic by file stem.
    """
    stems = _submodule_stems_on_disk(docs_root / module, module)
    if not stems:
        return []
    plan = load_order_plan(project_root)
    if not (plan and _plan_mandatory(plan)):
        return stems
    names = _plan_submodule_names(plan, module)
    if not names:
        return stems
    by_identity = {identity(stem): stem for stem in stems}
    used: set = set()
    result: List[str] = []
    for name in names:
        stem = name if name in stems else by_identity.get(identity(name))
        if stem and stem not in used:
            result.append(stem)
            used.add(stem)
    result.extend(stem for stem in stems if stem not in used)
    return result


def resolve_runner_model(
    project_root: Path,
    runner_overrides: Optional[Dict[str, str]] = None,
    model_overrides: Optional[Dict[str, str]] = None,
) -> tuple:
    """Resolve the analyst runner/model, applying live UI overrides last."""
    if resolve_analyst_runner_model is None:  # pragma: no cover
        return "copilot", "", {}
    runner_name, model_name, runners = resolve_analyst_runner_model(project_root)
    for key, override in (runner_overrides or {}).items():
        if key == "analyst" and override and override in runners:
            runner_name = override
    for key, override in (model_overrides or {}).items():
        if key == "analyst" and override:
            model_name = override
    return runner_name, model_name, runners


def run_ordering(
    project_root: Path,
    runners: Optional[Dict[str, Any]] = None,
    runner_name: Optional[str] = None,
    model_name: Optional[str] = None,
    runner_overrides: Optional[Dict[str, str]] = None,
    model_overrides: Optional[Dict[str, str]] = None,
    log_callback: Any = None,
    stop_event: Any = None,
    phase_callback: Any = None,
    progress_callback: Any = None,
) -> Any:
    """Run the LLM-based ordering step (default ordering path).

    When ``runners``/``runner_name``/``model_name`` are omitted, the analyst
    runner/model are resolved centrally (runtime config + project.config.json +
    live overrides). Returns ``OrderingResult``.
    """
    if run_module_ordering is None:  # pragma: no cover
        return None
    if runners is None or runner_name is None or model_name is None:
        resolved_name, resolved_model, resolved_runners = resolve_runner_model(
            project_root, runner_overrides, model_overrides
        )
        if runners is None:
            runners = resolved_runners
        if runner_name is None:
            runner_name = resolved_name
        if model_name is None:
            model_name = resolved_model
    assert isinstance(runners, dict)
    assert isinstance(runner_name, str)
    assert isinstance(model_name, str)
    return run_module_ordering(
        project_root=project_root,
        runners=runners,
        runner_name=runner_name,
        model_name=model_name,
        log_callback=log_callback,
        stop_event=stop_event,
        phase_callback=phase_callback,
        progress_callback=progress_callback,
    )
