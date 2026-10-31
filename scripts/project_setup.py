"""
project_setup.py — Editable project identity and output repository (Bloque 1).

Shared by the CLI (``mg project``) and the
dashboard API (``/api/project-setup``). It reads/writes exactly three values:

  * ``project.name`` and ``project.slug`` in ``project.config.json``;
  * ``output.git.repository`` in the active runtime YAML;
    (active runtime YAML: ``orchestration/runtime.config.yaml`` or ``SEM_RUNTIME_CONFIG``).

The YAML is edited line-by-line so comments and formatting are preserved.
No printing / logging: callers decide how to report results.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import config_store
import yaml
from runtime_launcher_config import runtime_config_path

PROJECT_CONFIG_FILE = "project.config.json"
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SSH_SCP_RE = re.compile(r"^git@[^\s:/]+:[^\s/][^\s]*$")
_SSH_URL_RE = re.compile(r"^ssh://[^\s/]+/[^\s]+$")
_MAX_NAME_LEN = 120
_CLEAN_NAMES = frozenset({".migration-state", ".gitkeep"})
LOCKED_MESSAGE = (
    "Locked: output has already been generated. "
    "Run 'mg clean --generated-only' in the CLI to change the project name, slug, output repository."
)


class ProjectSetupLocked(ValueError):
    """Raised when project setup is edited after output has been generated."""


def project_config_path(project_root: Path) -> Path:
    """Return the path of ``project.config.json``.

    Args:
        project_root: Project root directory.

    Returns:
        Path to the project config file.
    """
    return Path(project_root) / PROJECT_CONFIG_FILE


def is_ssh_url(url: str) -> bool:
    """Return True for ``git@host:org/repo.git`` or ``ssh://host/org/repo.git`` URLs.

    Args:
        url: Candidate repository URL.

    Returns:
        Whether the URL is an accepted SSH Git URL.
    """
    text = str(url or "").strip()
    return bool(_SSH_SCP_RE.match(text) or _SSH_URL_RE.match(text))


def validate_project_setup(name: str, slug: str, repository: str) -> List[str]:
    """Validate the editable project setup values.

    Args:
        name: Project name (``project.name``).
        slug: Project slug (``project.slug``), lowercase words separated by dashes.
        repository: Output Git SSH URL (``output.git.repository``); empty is allowed.

    Returns:
        List of human-readable errors (empty when valid).
    """
    errors: List[str] = []
    name_text = str(name or "").strip()
    if not name_text:
        errors.append("name is required")
    elif len(name_text) > _MAX_NAME_LEN or any(ord(ch) < 32 for ch in name_text):
        errors.append(f"name must be a single line of at most {_MAX_NAME_LEN} characters")
    if not _SLUG_RE.match(str(slug or "").strip()):
        errors.append("slug must be lowercase letters/digits separated by dashes (e.g. my-project)")
    repo_text = str(repository or "").strip()
    if repo_text and not is_ssh_url(repo_text):
        errors.append("repository must be an SSH URL (e.g. git@gitlab.com:org/repo.git)")
    return errors


def get_project_setup(project_root: Path) -> Dict[str, str]:
    """Read the current project name, slug, active_app, output repository.

    Args:
        project_root: Project root directory.

    Returns:
        Dict with ``name``, ``slug``, ``active_app``, ``repository``
        (empty strings if missing).
    """
    data = _read_project_config(project_root)
    project = data.get("project")
    project = project if isinstance(project, dict) else {}
    ts = data.get("target_stack")
    root = Path(project_root)
    return {
        "name": str(project.get("name") or ""),
        "slug": str(project.get("slug") or ""),
        "active_app": str((ts or {}).get("active_app") or "") if isinstance(ts, dict) else "",
        "repository": _read_repository(root),
    }


def get_source_repo(project_root: Path) -> Dict[str, str]:
    """Read the remembered source repository (``source.git`` in ``project.config.json``).

    Args:
        project_root: Project root directory.

    Returns:
        Dict with ``repository`` and ``branch`` (empty strings if missing).
    """
    try:
        source = _read_project_config(project_root).get("source")
    except ValueError:
        return {"repository": "", "branch": ""}
    git = source.get("git") if isinstance(source, dict) else None
    git = git if isinstance(git, dict) else {}
    return {"repository": str(git.get("repository") or "").strip(), "branch": str(git.get("branch") or "").strip()}


def save_source_repo(project_root: Path, repository: Optional[str] = None, branch: Optional[str] = None) -> Dict[str, str]:
    """Persist the source repository URL/branch typed in Setup.

    Unlike :func:`save_project_setup` this is only a remembered input (not part of
    the output lock), so it is never blocked by generated output. ``None`` keeps the
    current value.

    Args:
        project_root: Project root directory.
        repository: Source Git SSH URL (empty allowed) or None to keep it.
        branch: Source branch (empty allowed) or None to keep it.

    Returns:
        Dict with the stored ``repository`` and ``branch``.

    Raises:
        ValueError: If the URL is not an SSH URL or the file cannot be written.
    """
    root = Path(project_root)
    current = get_source_repo(root)
    new = {
        "repository": current["repository"] if repository is None else str(repository).strip(),
        "branch": current["branch"] if branch is None else str(branch).strip(),
    }
    if new["repository"] and not is_ssh_url(new["repository"]):
        raise ValueError("repository must be an SSH URL (e.g. git@gitlab.com:org/repo.git)")
    if new == current:
        return new
    data = _read_project_config(root)
    source = data.get("source")
    if not isinstance(source, dict):
        source = {}
        data["source"] = source
    git = source.get("git")
    if not isinstance(git, dict):
        git = {}
        source["git"] = git
    git["repository"] = new["repository"]
    git["branch"] = new["branch"]
    _save_project_values(root, data)
    return new


def clear_setup_ssh_fields(project_root: Path) -> List[str]:
    """Clear the source URL/branch and destination URL after a successful Clean.

    Prepare both edits before writing so an unavailable runtime config does not
    leave Setup half reset. Other project and runtime settings stay intact.
    """
    root = Path(project_root)
    cleared: List[str] = []
    source = get_source_repo(root)
    if source["repository"] or source["branch"]:
        data = _read_project_config(root)
        source_config = data.get("source")
        git = source_config.get("git") if isinstance(source_config, dict) else None
        if isinstance(git, dict):
            git["repository"] = ""
            git["branch"] = ""
            _save_project_values(root, data)
            cleared.extend(("source repository", "source branch"))

    if _read_repository(root):
        config_store.save_runtime_values(root, {"output.git.repository": ""})
        cleared.append("output repository")
    return cleared


def application_name(project_root: Path) -> str:
    """Name used to derive the output Git branch (slug > name > migration.project_name).

    Args:
        project_root: Project root directory.

    Returns:
        First non-empty candidate, or ``app``.
    """
    try:
        data = _read_project_config(project_root)
    except ValueError:
        data = {}
    project_raw, migration_raw = data.get("project"), data.get("migration")
    project: Dict[str, Any] = project_raw if isinstance(project_raw, dict) else {}
    migration: Dict[str, Any] = migration_raw if isinstance(migration_raw, dict) else {}
    for candidate in (project.get("slug"), project.get("name"), migration.get("project_name")):
        text = str(candidate or "").strip()
        if text:
            return text
    return "app"


def output_generated(generated_root: Path) -> bool:
    """Return True when real migration artefacts exist under ``generated_root``.

    Sentinel entries (``.migration-state``, ``.gitkeep``) and their contents do
    not count as generated output.

    Args:
        generated_root: The ``output/generated`` directory.

    Returns:
        Whether generation has already produced artefacts.
    """
    root = Path(generated_root)
    if not root.is_dir():
        return False
    for item in root.iterdir():
        if item.name in _CLEAN_NAMES:
            continue
        if item.is_dir():
            if any(child.is_file() and child.name not in _CLEAN_NAMES for child in item.rglob("*")):
                return True
        elif item.is_file():
            return True
    return False


def docs_indexed(project_root: Path) -> bool:
    """Return True once the documentation intake index has been built.

    Args:
        project_root: Project root directory.

    Returns:
        Whether ``pre-migration/documentation-index/canonical-model.json`` exists.
    """
    try:
        return (Path(project_root) / "pre-migration" / "documentation-index" / "canonical-model.json").is_file()
    except OSError:
        return False


def _default_generated_root(project_root: Path) -> Path:
    return Path(project_root) / "output" / "generated"


# ── Output layout (which generated folders go to ``code/`` and ``doc/`` in the output repo) ──

LAYOUT_TARGETS = ("code", "doc")
KNOWN_OUTPUT_DIRS = (
    "backend", "frontend", "data-libraries", "integration-clients", "reimplemented-libs", "specs", "reports",
)
_NON_PUBLISHABLE_DIRS = frozenset({".migration-state", ".git", "logs", "node_modules"})
_OUTPUT_DIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
LAYOUT_LOCKED_MESSAGE = (
    "Locked: the migration has already started. "
    "Run 'mg clean --generated-only' in the CLI to change which output folders go to code/ and doc/."
)


def available_output_dirs(generated_root: Optional[Path]) -> List[str]:
    """Folders of ``output/generated`` that can be mapped to ``code/`` or ``doc/``.

    Args:
        generated_root: The ``output/generated`` directory (may not exist yet).

    Returns:
        The known folders plus any extra top-level directory already generated,
        without internal state folders, sorted with the known ones first.
    """
    names = list(KNOWN_OUTPUT_DIRS)
    root = Path(generated_root) if generated_root else None
    if root and root.is_dir():
        for item in sorted(root.iterdir()):
            if (item.is_dir() and item.name not in names and item.name not in _NON_PUBLISHABLE_DIRS
                    and not item.name.startswith(".") and _OUTPUT_DIR_RE.match(item.name)):
                names.append(item.name)
    return names


def normalize_output_layout(layout: Any) -> Dict[str, List[str]]:
    """Validate an output layout and return it normalised.

    Args:
        layout: ``{"code": [...], "doc": [...]}`` (missing keys mean empty).

    Returns:
        Dict with sorted, de-duplicated ``code`` and ``doc`` folder names.

    Raises:
        ValueError: If the shape is wrong, a name is not a plain folder name, or a
            folder is assigned to both ``code`` and ``doc``.
    """
    if layout is None:
        layout = {}
    if not isinstance(layout, dict):
        raise ValueError("output layout must be an object with 'code' and 'doc' lists")
    unknown = set(layout) - set(LAYOUT_TARGETS)
    if unknown:
        raise ValueError(f"unknown output layout target(s): {', '.join(sorted(unknown))}")
    result: Dict[str, List[str]] = {}
    for target in LAYOUT_TARGETS:
        values = layout.get(target) or []
        if not isinstance(values, (list, tuple)):
            raise ValueError(f"output layout '{target}' must be a list of folder names")
        names: List[str] = []
        for value in values:
            name = str(value or "").strip()
            if not _OUTPUT_DIR_RE.match(name) or name in _NON_PUBLISHABLE_DIRS or ".." in name:
                raise ValueError(f"invalid output folder name: {name!r}")
            if name not in names:
                names.append(name)
        result[target] = sorted(names)
    both = set(result["code"]) & set(result["doc"])
    if both:
        raise ValueError(f"folder(s) assigned to both code and doc: {', '.join(sorted(both))}")
    return result


def get_output_layout(project_root: Path) -> Dict[str, List[str]]:
    """Read the saved output layout (``output_layout`` in ``project.config.json``).

    Args:
        project_root: Project root directory.

    Returns:
        ``{"code": [...], "doc": [...]}``; empty lists when nothing was chosen
        (nothing is published until the user picks folders in Setup).
    """
    try:
        raw = _read_project_config(project_root).get("output_layout")
        return normalize_output_layout(raw)
    except ValueError:
        return {"code": [], "doc": []}


def save_output_layout(
    project_root: Path,
    layout: Any,
    *,
    generated_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate and persist which generated folders go to ``code/`` and ``doc/``.

    Args:
        project_root: Project root directory.
        layout: ``{"code": [...], "doc": [...]}``.
        generated_root: ``output/generated`` directory used for the lock check.

    Returns:
        Dict with the saved ``output_layout`` and ``changed`` (bool).

    Raises:
        ProjectSetupLocked: If the migration already started and the layout would change.
        ValueError: If the layout is invalid or the config cannot be written.
    """
    root = Path(project_root)
    new = normalize_output_layout(layout)
    current = get_output_layout(root)
    changed = new != current
    if changed and output_generated(generated_root or _default_generated_root(root)):
        raise ProjectSetupLocked(LAYOUT_LOCKED_MESSAGE)
    if changed:
        data = _read_project_config(root)
        data["output_layout"] = new
        _save_project_values(root, data)
    return {"output_layout": new, "changed": changed}


def project_setup_status(project_root: Path, generated_root: Optional[Path] = None) -> Dict[str, Any]:
    """Current project setup plus the Setup / Start gating state.

    Args:
        project_root: Project root directory.
        generated_root: ``output/generated`` directory (defaults to project_root/output/generated).

    Returns:
        Dict with ``name``, ``slug``, ``repository``,
        ``locked`` (output already generated), ``docs_ready``, ``setup_ok``
        (name/slug/repository complete), ``missing`` (list of pending
        requirements) and ``start_allowed``.
    """
    root = Path(project_root)
    setup = get_project_setup(root)
    locked = output_generated(generated_root or _default_generated_root(root))
    ready = docs_indexed(root)
    missing = list(validate_project_setup(setup["name"], setup["slug"], setup["repository"]))
    if not setup["repository"]:
        missing.append("output repository is required")
    setup_ok = locked or not missing
    if not ready:
        missing.append("documentation not validated")
    source = get_source_repo(root)
    app_warning = warn_active_app_vs_repository(setup.get("active_app", ""), setup.get("repository", ""))
    return {
        **setup,
        "source_repository": source["repository"],
        "source_branch": source["branch"],
        "output_layout": get_output_layout(root),
        "available_output_dirs": available_output_dirs(generated_root or _default_generated_root(root)),
        "profiles_catalog": get_profiles_catalog(root),
        "active_app_warning": app_warning or "",
        "locked": locked,
        "docs_ready": ready,
        "setup_ok": setup_ok,
        "missing": [] if locked else missing,
        "start_allowed": locked or not missing,
    }


def save_project_setup(
    project_root: Path,
    *,
    name: Optional[str] = None,
    slug: Optional[str] = None,
    active_app: Optional[str] = None,
    repository: Optional[str] = None,
    generated_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate and persist project name/slug, active_app, output repository.

    ``None`` keeps the current value. Nothing is written when validation fails
    or when output has already been generated (values are locked).

    Args:
        project_root: Project root directory.
        name: New ``project.name`` or None to keep it.
        slug: New ``project.slug`` or None to keep it.
        active_app: New ``target_stack.active_app`` or None to keep it. Empty string clears it.
        repository: New ``output.git.repository`` or None to keep it.
        generated_root: ``output/generated`` directory used for the lock check.

    Returns:
        Dict with the saved values and ``changed`` keys.

    Raises:
        ProjectSetupLocked: If output already exists and a value would change.
        ValueError: If any value is invalid or the config files cannot be updated.
    """
    root = Path(project_root)
    current = get_project_setup(root)
    new = {
        "name": current["name"] if name is None else str(name).strip(),
        "slug": current["slug"] if slug is None else str(slug).strip(),
        "active_app": current["active_app"] if active_app is None else str(active_app).strip(),
        "repository": current["repository"] if repository is None else str(repository).strip(),
    }
    changed = [key for key in ("name", "slug", "active_app", "repository") if new[key] != current[key]]
    if changed and output_generated(generated_root or _default_generated_root(root)):
        raise ProjectSetupLocked(LOCKED_MESSAGE)
    errors = validate_project_setup(new["name"], new["slug"], new["repository"])
    if errors:
        raise ValueError("; ".join(errors))

    if {"name", "slug", "active_app"} & set(changed):
        _apply_project_values(root, new["name"], new["slug"], new["active_app"])
    runtime_values = {
        path: new[key] for key, path in _RUNTIME_PATHS.items() if key in changed
    }
    if runtime_values:
        config_store.save_runtime_values(root, runtime_values)
    return {**new, "changed": changed}


def save_output_settings(
    project_root: Path,
    *,
    repository: Optional[str] = None,
) -> Dict[str, Any]:
    """Change only the output destination (git URL), even after output exists.

    The generated-output lock protects name/slug/layout; the destination must stay
    fixable when a run fails on its output preflight (the dashboard gates who may call this).

    Raises:
        ValueError: If a value is invalid or the file is not writable.
    """
    root = Path(project_root)
    current = get_project_setup(root)
    new = {
        "repository": current["repository"] if repository is None else str(repository).strip(),
    }
    if repository is not None and not new["repository"]:
        raise ValueError("repository is required")
    errors = validate_project_setup(current["name"] or "x", current["slug"] or "x", new["repository"])
    if errors:
        raise ValueError("; ".join(errors))
    changed = [key for key in new if new[key] != current[key]]
    if changed:
        config_store.save_runtime_values(root, {_RUNTIME_PATHS[key]: new[key] for key in changed})
    return {**new, "changed": changed}


def get_profiles_catalog(project_root: Path) -> List[Dict[str, str]]:
    """Return the profiles catalog for the active stack, or [] if none declared."""
    root = Path(project_root)
    try:
        data = _read_project_config(root)
        stack_id = str((data.get("target_stack") or {}).get("active") or "").strip()
    except ValueError:
        return []
    if not stack_id:
        return []
    manifest_path = root / "orchestration" / "target-stacks" / stack_id.replace("_", "-") / "stack.manifest.yaml"
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    except (FileNotFoundError, OSError, yaml.YAMLError):
        return []
    catalog_rel = str(raw.get("profiles_catalog") or "").strip()
    if not catalog_rel:
        return []
    catalog_path = root / catalog_rel
    try:
        entries = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return []
    return entries if isinstance(entries, list) else []


def get_active_app(project_root: Path) -> str:
    """Read ``target_stack.active_app`` from ``project.config.json`` (empty string if unset)."""
    try:
        data = _read_project_config(Path(project_root))
        ts = data.get("target_stack")
        return str((ts or {}).get("active_app") or "").strip() if isinstance(ts, dict) else ""
    except ValueError:
        return ""


def warn_active_app_vs_repository(active_app: str, repository: str) -> Optional[str]:
    """Return a warning string when active_app and repository look mismatched, or None."""
    app = str(active_app or "").strip()
    repo = str(repository or "").strip()
    if not app or not repo:
        return None
    segment = re.sub(r"\.git$", "", repo.rstrip("/"))
    segment = segment.split("/")[-1].split(":")[-1].lower()
    app_lower = app.lower()
    if app_lower and segment and app_lower not in segment and segment not in app_lower:
        return (
            f"The repository URL suggests '{segment}' but the selected app profile is '{app}'. "
            "Confirm this is the correct destination repository."
        )
    return None


# ── Internal helpers ──────────────────────────────────────────────────────────

_RUNTIME_PATHS = {
    "repository": "output.git.repository",
}


def _read_project_config(project_root: Path) -> Dict[str, Any]:
    """project.config.json with the values edited from the UI taken from the database."""
    path = project_config_path(project_root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read {path.name}: {exc}") from exc
    return config_store.load_project_config(Path(project_root), data if isinstance(data, dict) else {})


def _save_project_values(project_root: Path, data: Dict[str, Any]) -> None:
    config_store.save_project_config(Path(project_root), data)


def _runtime_raw(project_root: Path) -> Dict[str, Any]:
    """runtime.config.yaml with the values edited from the UI taken from the database."""
    yaml_path = runtime_config_path(Path(project_root))
    try:
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raw = {}
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"Cannot read runtime config {yaml_path}: {exc}") from exc
    return config_store.apply_runtime_overlay(Path(project_root), raw if isinstance(raw, dict) else {})


def _runtime_block(project_root: Path, name: str) -> Dict[str, Any]:
    output = _runtime_raw(project_root).get("output")
    block = output.get(name) if isinstance(output, dict) else None
    return block if isinstance(block, dict) else {}


def _read_repository(project_root: Path) -> str:
    return str(_runtime_block(project_root, "git").get("repository") or "").strip()


def _apply_project_values(project_root: Path, name: str, slug: str, active_app: str) -> None:
    data = _read_project_config(project_root)
    project = data.get("project")
    if not isinstance(project, dict):
        project = {}
        data["project"] = project
    project["name"] = name
    project["slug"] = slug
    ts = data.get("target_stack")
    if isinstance(ts, dict):
        ts["active_app"] = active_app if active_app else None
    _save_project_values(project_root, data)
