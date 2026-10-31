"""One-project-at-a-time guard shared by the dashboard API.

The configuration describes ONE project. Starting a migration or a code analysis while the
data of another project is still there requires an explicit reset. Stacks (the Stack builder
output and ``orchestration/target-stacks``), agent models/runners/providers and LLM
credentials are never touched.

The owner of the data is recorded in ``output/.project.json`` the first time a tool starts.
Data without a marker belongs to the configured project.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, List

import config_store
from project_setup import get_project_setup, output_generated

MARKER_NAME = ".project.json"


def _marker(output_root: Path) -> Path:
    return Path(output_root) / MARKER_NAME


def _read_marker(output_root: Path) -> Dict[str, Any]:
    try:
        data = json.loads(_marker(output_root).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _analysis_has_data(root: Path) -> bool:
    import code_analysis

    base = code_analysis.analysis_root(root)
    try:
        return base.is_dir() and any(base.iterdir())
    except OSError:
        return False


def inspect_project(root: Path, generated_root: Path, output_root: Path) -> Dict[str, Any]:
    """What a previous project left behind and who owns it."""
    root = Path(root)
    configured = get_project_setup(root)
    migration = output_generated(generated_root)
    analysis = _analysis_has_data(root)
    marker = _read_marker(output_root)
    has_data = migration or analysis
    owner_slug = str(marker.get("slug") or configured["slug"]) if has_data else ""
    owner_name = str(marker.get("name") or configured["name"]) if has_data else ""
    items: List[str] = []
    if migration:
        items.append("Migration output and state")
    if analysis:
        items.append("Code analysis output")
    return {
        "has_data": has_data,
        "migration_output": migration,
        "analysis_output": analysis,
        "slug": owner_slug,
        "name": owner_name,
        "configured": {"name": configured["name"], "slug": configured["slug"]},
        "items": items,
    }


def conflict(info: Dict[str, Any]) -> bool:
    """True when the data on disk belongs to a project other than the configured one."""
    return bool(info["has_data"]) and info["slug"] != info["configured"]["slug"]


def stamp_project(root: Path, output_root: Path) -> None:
    """Record the configured project as owner of the data the tool is about to create."""
    configured = get_project_setup(Path(root))
    path = _marker(output_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps({"name": configured["name"], "slug": configured["slug"]}), encoding="utf-8")
    os.replace(tmp, path)


def _reset_config(root: Path) -> None:
    data = config_store.load_project_config(root)
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    project.update(name="", slug="")
    data["project"] = project
    target = data.get("target_stack")
    if isinstance(target, dict):
        target["active_app"] = None
    data["source"] = {"git": {"repository": "", "branch": ""}}
    data.pop("output_layout", None)
    config_store.save_project_config(root, data)
    config_store.save_runtime_values(root, {
        "output.git.repository": "",
    })


def reset_project(root: Path, output_root: Path, *, keep_config: bool = False) -> Dict[str, Any]:
    """Delete the previous project's data (and, unless ``keep_config``, its configuration).

    Order matters: the analysis state is read before the migration clean empties output/,
    and the configuration is wiped last because the clean needs the output repository.
    """
    import code_analysis
    from clean_project import run_clean

    root = Path(root)
    removed: List[str] = []
    removed_from_input = code_analysis.clean(root)["removed_from_input"]
    removed.append("analysis")
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        code = run_clean(root, "generated-only")
    if code != 0:
        raise RuntimeError(err.getvalue().strip().splitlines()[-1] if err.getvalue().strip() else "clean failed")
    removed.append("migration")
    shutil.rmtree(_marker(output_root), ignore_errors=True)
    with contextlib.suppress(OSError):
        _marker(output_root).unlink()
    if not keep_config:
        _reset_config(root)
        removed.append("configuration")
    return {"removed": removed, "removed_from_input": removed_from_input}
