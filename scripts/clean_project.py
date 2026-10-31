#!/usr/bin/env python3
"""
Project cleaner.

Modes
-----
  --generated-only
                  Remove generated output and reset preflight state.
                  Preserves input and both CodeGraph projects.

  --output-only   Archive the traceability, then empty output/generated,
                  output/run-status and output/logs/modules (output/config,
                  output/logs/runs and output/logs/history are kept), plus
                  orchestration/state, __pycache__ and the generated
                  pre-migration scope (scope manifests, dependency graphs,
                  spec-input, indexes), keeping only the shipped
                  legacy-doc-prep/ template.
                  Both CodeGraph projects are preserved and refreshed before
                  the next migration unit.
                  Safe to run before any pipeline execution.

  --full          Everything in --output-only PLUS:
                  - Unused standalone legacy wrapper scripts.
                  - Validate scripts not used by phase1/phase2/e2e.
                  - Orphan workflow YAML files superseded by phase1/phase2.
                  - .github/workflows/ingestion-check.yml (not wired up).

  --dry-run       Print what would be removed without removing anything.
                  Works with both --output-only and --full.

Usage
-----
  python3 scripts/clean_project.py --generated-only
  python3 scripts/clean_project.py --generated-only --dry-run
  python3 scripts/clean_project.py --output-only
  python3 scripts/clean_project.py --output-only --dry-run
  python3 scripts/clean_project.py --full
  python3 scripts/clean_project.py --full --dry-run

Workspace
---------
  output/ (logs included) and pre-migration/ are resolved against the workspace, using
  the same variable as docker-compose.yml bind mounts:
    1. MG_WORKSPACE env var
    2. SEM_WORKSPACE_ROOT env var
    3. MG_WORKSPACE / SEM_WORKSPACE_ROOT in .env.local (or .env)
    4. the repository root (default)
  Example (dashboard running in Docker on C:\\temp\\mg-pruebas):
    $env:MG_WORKSPACE = "C:\\temp\\mg-pruebas"
    py scripts/clean_project.py --output-only
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import List, Optional, Tuple

import yaml
from env_config import read_project_env
from error_groups import BEST_EFFORT
from workspace import MigrationPaths
from workspace_lock import (
    WorkspaceLock,
    WorkspaceLockError,
    acquire_workspace_lock,
    describe_workspace_lock_owner,
    read_workspace_lock,
)

# Tool repository root (scripts/, orchestration/, .github/ ...).
ROOT = Path(__file__).resolve().parent.parent

_WORKSPACE_ENV_KEYS = ("MG_WORKSPACE", "SEM_WORKSPACE_ROOT")


def _workspace_from_env_files() -> Optional[str]:
    """Read MG_WORKSPACE / SEM_WORKSPACE_ROOT from the repo .env files.

    Mirrors mg.py, which loads .env.local (or .env) before resolving the
    workspace, so `clean_project.py` targets the same folder without having to
    export the variable in every shell.
    """
    values = read_project_env(ROOT)
    for key in _WORKSPACE_ENV_KEYS:
        if values.get(key):
            return values[key]
    return None


def _resolve_workspace() -> Path:
    """Workspace holding output/ (incl. output/logs/) and pre-migration/.

    Same precedence as the rest of the toolchain and docker-compose.yml
    (`${MG_WORKSPACE:-..}` bind mounts): MG_WORKSPACE, then
    SEM_WORKSPACE_ROOT, then the repo .env files, then the repo root.
    """
    for key in _WORKSPACE_ENV_KEYS:
        value = os.environ.get(key)
        if value:
            path = Path(value).expanduser()
            return (path if path.is_absolute() else ROOT / path).resolve()
    value = _workspace_from_env_files()
    if value:
        path = Path(value).expanduser()
        return (path if path.is_absolute() else ROOT / path).resolve()
    return ROOT


# Workspace root with the generated data (may differ from ROOT when the
# dashboard runs in Docker with MG_WORKSPACE bind mounts).
WORKSPACE = ROOT

_PATHS: Optional[MigrationPaths] = None

def _workspace_path(rel: str) -> Path:
    """Resolve a relative path that may live inside the workspace root."""
    if _PATHS is None:
        return WORKSPACE / rel
    # Map known workspace-relative paths to their configured locations
    _MAP = {
        "output": _PATHS.output_root,
        "pre-migration": _PATHS.pre_migration_root,
        "output/generated": _PATHS.generated_root,
        "state": _PATHS.state_root,
    }
    return _MAP.get(rel, WORKSPACE / rel)


def _output_roots() -> List[Path]:
    roots = [_workspace_path("output")]
    generated = _workspace_path("output/generated")
    if generated != roots[0] and roots[0] not in generated.parents:
        roots.append(generated)
    return roots

# ---------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------

# Everything under these directories is generated output — safe to wipe.
# Individual generated/runtime files to delete (not whole dirs).
# The two CodeGraph projects live under pre-migration/codegraph by default.
OUTPUT_FILES = [
    "orchestration/state/current_run.json",
]

# Everything under pre-migration/ is generated at runtime from the client's
# legacy code/docs (scope manifests, dependency graphs, spec-input, indexes),
# except the tool's shipped prompt templates and doc-prep scripts. Mirrors the
# .gitignore rule: pre-migration/* ignored, legacy-doc-prep/ reincluded.
PRE_MIGRATION_ROOT = "pre-migration"
PRE_MIGRATION_KEEP = {"legacy-doc-prep", "codegraph", ".sem-clean.lock", ".sem-workspace.lock"}

# Clean empties output/generated, output/run-status and output/logs/modules, but
# keeps output/config (LLM credentials), output/logs/runs and output/logs/history
# (archived traceability snapshots).
OUTPUT_KEEP: set[str] = {"config", "stack-builder"}
LOGS_KEEP: set[str] = {"runs", "history", "stack-builder"}

# Standalone legacy CLI wrappers not called by the active migration workflow.
STANDALONE_WRAPPER_SCRIPTS = [
    "scripts/build_business_knowledge.py",
    "scripts/build_business_rules.py",
    "scripts/build_data_model_reconstruction.py",
    "scripts/build_functional_scenarios.py",
    "scripts/build_vertical_reality_model.py",
    "scripts/extract_legacy_evidence.py",
    "scripts/extract_sql_catalog.py",
    "scripts/generate_codegraph.py",
    "scripts/generate_contracts.py",
    "scripts/generate_from_contracts.py",
    "scripts/generate_solution_pre_development.py",
    "scripts/generate_task_backlog.py",
]

# Validate scripts not called by the current migration workflow.
UNUSED_VALIDATE_SCRIPTS = [
    "scripts/validate_agent_review_refinement.py",
    "scripts/validate_blocker_resolution.py",
    "scripts/validate_business_rules.py",
    "scripts/validate_codegraph.py",
    "scripts/validate_evidence_manifest.py",
    "scripts/validate_solution_pre_development.py",
    "scripts/validate_traceability.py",
    "scripts/validate_ui_reconstruction_contract.py",
    "scripts/validate_quality_gates.sh",
]


# Workflow YAML files superseded by phase1/phase2 scripts.
UNUSED_WORKFLOWS = [
    "orchestration/workflows/build_vertical_reality.yaml",
    "orchestration/workflows/discover_legacy.yaml",
    "orchestration/workflows/generate_solution.yaml",
]

# GitHub Actions workflow not wired to any CI job in this repo.
UNUSED_CI = [
    ".github/workflows/ingestion-check.yml",
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _label(path: Path) -> str:
    for base in (WORKSPACE, ROOT):
        try:
            return str(path.relative_to(base))
        except ValueError:
            continue
    return str(path)


_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _lstat(path: Path) -> Optional[os.stat_result]:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _is_link_like(st: os.stat_result) -> bool:
    """True for symlinks, junctions and any other Windows reparse point.

    WSL/Docker-created symlinks (IO_REPARSE_TAG_LX_SYMLINK) are not reported by
    Path.is_symlink()/is_junction() on Windows, and following them raises
    WinError 1920, so they must be detected via the raw reparse attribute.
    """
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _retry_writable(func, path: Path) -> None:
    """Run func(path); on PermissionError clear the read-only bit and retry once."""
    try:
        func(path)
    except PermissionError:
        os.chmod(path, stat.S_IWRITE)
        func(path)


def _unlink_link(path: Path, st: os.stat_result) -> None:
    """Remove the link itself, never its target."""
    try:
        _retry_writable(os.unlink, path)
    except OSError:
        if stat.S_ISDIR(st.st_mode):
            _retry_writable(os.rmdir, path)
        else:
            raise


def _same_directory(st: os.stat_result, path: Path) -> bool:
    other = _lstat(path)
    return (
        other is not None and stat.S_ISDIR(other.st_mode) and not _is_link_like(other)
        and (st.st_dev, st.st_ino) == (other.st_dev, other.st_ino)
    )


def _preserve_directory(path: Path, st: os.stat_result) -> bool:
    if os.path.ismount(path):
        return True
    roots = (
        *_output_roots(), _workspace_path("output/generated"), _workspace_path("state"),
        _workspace_path("pre-migration"),
    )
    # Bind sources can also be visible through a parent mount at another path.
    return any(_same_directory(st, root) for root in roots)


def _force_remove(path: Path) -> None:
    """Recursively remove path without ever following links/reparse points."""
    st = _lstat(path)
    if st is None:
        return
    if _is_link_like(st):
        _unlink_link(path, st)
    elif stat.S_ISDIR(st.st_mode):
        if _PATHS is not None:
            evidence = (
                _PATHS.input_root, _PATHS.legacy_code, _PATHS.ddl, _PATHS.documentation,
                _PATHS.legacy_graph_root, _PATHS.target_graph_root,
            )
            if any(_same_directory(st, root) for root in evidence):
                raise ValueError(f"Refusing to remove input or CodeGraph evidence through an alias: {path}")
        preserve = _preserve_directory(path, st)
        with os.scandir(path) as it:
            children = [Path(entry.path) for entry in it]
        for child in children:
            _force_remove(child)
        if not preserve:
            _retry_writable(os.rmdir, path)
    else:
        _retry_writable(os.unlink, path)


def _is_real_dir(path: Path) -> bool:
    """is_dir() that does not follow links (safe for WSL symlinks on Windows)."""
    st = _lstat(path)
    return st is not None and stat.S_ISDIR(st.st_mode) and not _is_link_like(st)


def _remove_child(child: Path, warnings: List[str]) -> None:
    """Remove a file or directory, collecting OS errors as warnings instead of crashing."""
    try:
        _force_remove(child)
    except PermissionError as exc:
        warnings.append(f"  skip (permission denied): {_label(child)} — {exc.strerror}")
    except OSError as exc:
        warnings.append(f"  skip (os error): {_label(child)} — {exc.strerror or exc}")


def _clear_output_dir(directory: Path, warnings: List[str]) -> None:
    """Empty an output directory without deleting it, sparing config and the run/history logs."""
    is_output_root = directory == _workspace_path("output")
    for child in list(directory.iterdir()):
        if is_output_root and child.name in OUTPUT_KEEP:
            continue
        if is_output_root and child.name == "logs" and _is_real_dir(child):
            for entry in list(child.iterdir()):
                if entry.name not in LOGS_KEEP:
                    _remove_child(entry, warnings)
            continue
        _remove_child(child, warnings)


def _collect_output(dry: bool, warnings: List[str]) -> List[Tuple[str, str]]:
    """Collect output dirs + files to remove. Returns list of (action, label)."""
    actions: List[Tuple[str, str]] = []

    for p in _output_roots():
        if p.exists():
            actions.append(("rmdir", _label(p)))
            if not dry:
                # Clear contents without deleting the directory so Docker
                # bind-mount points are handled safely. Symlinks are unlinked
                # rather than rmtree'd to avoid OSError on symlink dirs.
                _clear_output_dir(p, warnings)
        if not dry:
            p.mkdir(parents=True, exist_ok=True)

    for rel in OUTPUT_FILES:
        p = ROOT / rel
        if p.exists():
            actions.append(("rm", _label(p)))
            if not dry:
                p.unlink()

    # __pycache__ anywhere under scripts/
    for cache in list((ROOT / "scripts").rglob("__pycache__")):
        actions.append(("rmdir", _label(cache)))
        if not dry:
            _remove_child(cache, warnings)

    # Generated pre-migration scope (manifests, graphs, spec-input, indexes),
    # keeping only the shipped prompt templates / doc-prep scripts.
    actions.extend(_collect_pre_migration(dry, warnings))

    # Clean the engine runtime state (run locks, current.json).
    actions.extend(_collect_state(dry, warnings))

    return actions


TOKEN_USAGE_FILES = [
    "output/generated/.migration-state/token-usage.json",
    "output/generated/.migration-state/token-usage-events.jsonl",
]

def _token_usage_paths() -> List[Path]:
    if _PATHS is not None:
        return [
            _PATHS.state_root / "token-usage.json",
            _PATHS.state_root / "token-usage-events.jsonl",
        ]
    return [WORKSPACE / rel for rel in TOKEN_USAGE_FILES]


def _collect_state(
    dry: bool, warnings: List[str], preserve_files: Tuple[Path, ...] = (),
) -> List[Tuple[str, str]]:
    """Clean the engine runtime state (locks, current.json, run artefacts)."""
    actions: List[Tuple[str, str]] = []
    state_dir = _workspace_path("state")
    if not _is_real_dir(state_dir):
        return actions
    for entry in sorted(state_dir.iterdir()):
        if entry in preserve_files:
            continue
        actions.append(("rmdir" if _is_real_dir(entry) else "rm", _label(entry)))
        if not dry:
            _remove_child(entry, warnings)
    return actions


def _collect_pre_migration(dry: bool, warnings: List[str]) -> List[Tuple[str, str]]:
    """Clean generated pre-migration files while retaining CodeGraph projects."""
    actions: List[Tuple[str, str]] = []
    pre_migration = _workspace_path(PRE_MIGRATION_ROOT)
    keep = set(PRE_MIGRATION_KEEP)
    if _PATHS is not None:
        for graph in ("legacy", "target"):
            try:
                relative = _PATHS.graph_project(graph).relative_to(pre_migration)
            except ValueError:
                continue
            if relative.parts:
                keep.add(relative.parts[0])
    if _is_real_dir(pre_migration):
        for entry in sorted(pre_migration.iterdir()):
            if entry.name in keep:
                continue
            actions.append(("rmdir" if _is_real_dir(entry) else "rm", _label(entry)))
            if not dry:
                _remove_child(entry, warnings)
    return actions


def _collect_generated_only(dry: bool, keep_token_usage: bool = False, warnings: Optional[List[str]] = None) -> List[Tuple[str, str]]:
    """Empty the output directory and all runtime pre-migration state.

    Removes the contents of output/ (generated code, specs, reports,
    run-status, logs/modules, .migration-state, and any other subdirectory)
    except output/config, output/logs/runs and output/logs/history.  When
    keep_token_usage is set, the token cost files under .migration-state are
    preserved across the wipe.

    All generated pre-migration files (documentation-index/, migration context,
    input-mode selection, …) are also removed so that the dashboard requires
    re-running preflight validation before the next migration start.
    The legacy-doc-prep/ template directory is always preserved.

    The engine runtime state (run locks, current.json) is cleaned.
    """
    actions: List[Tuple[str, str]] = []
    _w = warnings if warnings is not None else []

    preserved: List[Tuple[Path, bytes]] = []
    if keep_token_usage and not dry:
        for p in _token_usage_paths():
            if p.is_file():
                preserved.append((p, p.read_bytes()))

    # Preserve usage before clearing state, which may live inside output/.
    actions.extend(_collect_pre_migration(dry, _w))
    actions.extend(_collect_state(dry, _w, tuple(_token_usage_paths()) if keep_token_usage else ()))

    for output_dir in _output_roots():
        if output_dir.exists():
            label = _label(output_dir)
            if keep_token_usage:
                label += " (keeping token usage files)"
            actions.append(("rmdir", label))
            if not dry:
                _clear_output_dir(output_dir, _w)
        if not dry:
            output_dir.mkdir(parents=True, exist_ok=True)

    if not dry:
        for path, payload in preserved:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)

    return actions


def _collect_full(dry: bool) -> List[Tuple[str, str]]:
    """Collect unused source files to remove in --full mode."""
    actions: List[Tuple[str, str]] = []

    groups = [
        ("standalone wrappers", STANDALONE_WRAPPER_SCRIPTS),
        ("unused validators",   UNUSED_VALIDATE_SCRIPTS),
        ("superseded workflows", UNUSED_WORKFLOWS),
        ("unused CI",          UNUSED_CI),
    ]

    for group_name, paths in groups:
        for rel in paths:
            p = ROOT / rel
            if p.exists():
                actions.append((f"rm [{group_name}]", _label(p)))
                if not dry:
                    p.unlink()

    return actions


def _recreate_placeholder(rel: str, dry: bool) -> None:
    """Ensure a directory exists with a .gitkeep after cleaning."""
    p = _workspace_path(rel)
    if not dry:
        p.mkdir(parents=True, exist_ok=True)
        keep = p / ".gitkeep"
        if not any(p.iterdir()):
            keep.touch()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean generated output and optionally unused project files.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--generated-only", action="store_true",
                      help="Remove generated output and reset preflight state.")
    mode.add_argument("--output-only", action="store_true",
                      help="Remove generated output (output/, logs, caches) and pre-migration scope.")
    mode.add_argument("--full", action="store_true",
                      help="Remove output AND unused scripts/schemas/workflows.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be removed without removing anything.")
    parser.add_argument("--keep-token-usage", action="store_true",
                        help="Preserve token cost files under .migration-state (only with --generated-only).")
    args = parser.parse_args(argv)
    selected_mode = "generated-only" if args.generated_only else "full" if args.full else "output-only"
    return run_clean(ROOT, selected_mode, dry_run=args.dry_run, keep_token_usage=args.keep_token_usage)


def _check_clean_paths() -> None:
    protected = {ROOT.resolve(), WORKSPACE.resolve(), Path.home().resolve(), Path(WORKSPACE.anchor)}
    if _PATHS is not None:
        inputs = tuple(path.resolve() for path in (
            _PATHS.input_root, _PATHS.legacy_code, _PATHS.ddl, _PATHS.documentation,
        ))
        protected.update(inputs)
        immutable = (*inputs, _PATHS.legacy_graph_root.resolve(), _PATHS.target_graph_root.resolve())
        for target in (*_output_roots(), _workspace_path("state")):
            resolved = target.resolve()
            target_stat = _lstat(target)
            for evidence in immutable:
                if (
                    evidence == resolved or evidence in resolved.parents or resolved in evidence.parents
                    or target_stat is not None and _same_directory(target_stat, evidence)
                ):
                    raise ValueError(f"Clean path overlaps input or CodeGraph evidence: {target}")
    for target in (*_output_roots(), _workspace_path("pre-migration"), _workspace_path("state")):
        resolved = target.resolve()
        if target.is_symlink() or any(path == resolved or resolved in path.parents for path in protected):
            raise ValueError(f"Refusing unsafe clean path: {target}")


def _check_inactive() -> None:
    roots = {_workspace_path("state")}
    for root in roots:
        current = root / "current.json"
        if current.is_file():
            data = json.loads(current.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"Invalid migration state: {current}")
            if data.get("status") in {"starting", "running", "stopping"}:
                raise ValueError("Cannot clean while a migration is active. Run 'mg stop' first.")
        if (root / "locks" / "workspace.lock").exists():
            raise ValueError(f"Cannot clean while a migration lock exists: {root / 'locks/workspace.lock'}")


def run_clean(
    project_root: Path,
    mode: str = "generated-only",
    *,
    dry_run: bool = False,
    keep_token_usage: bool = False,
) -> int:
    """Run CLI-only cleanup against the same configured paths as the engine."""
    global ROOT, WORKSPACE, _PATHS
    if mode not in {"generated-only", "output-only", "full"}:
        print(f"mg: invalid clean mode: {mode}", file=sys.stderr)
        return 2
    if keep_token_usage and mode != "generated-only":
        print("mg: --keep-token-usage requires --generated-only", file=sys.stderr)
        return 2
    previous = ROOT, WORKSPACE, _PATHS
    cleanup_lock: Optional[WorkspaceLock] = None
    old_workspace = os.environ.get("SEM_WORKSPACE_ROOT")
    try:
        from runtime_launcher_config import load_runtime_yaml
        from workspace import MigrationPaths

        ROOT = Path(project_root).expanduser().resolve()
        configured_workspace = (
            Path(os.environ.get("SEM_WORKSPACE_ROOT") or ROOT).resolve()
            if os.environ.get("SEM_IN_CONTAINER")
            else _resolve_workspace()
        )
        if configured_workspace != ROOT:
            os.environ["SEM_WORKSPACE_ROOT"] = str(configured_workspace)
        _PATHS = MigrationPaths(ROOT, load_runtime_yaml(ROOT))
        WORKSPACE = _PATHS.workspace_root
        _check_clean_paths()
        args = SimpleNamespace(
            generated_only=mode == "generated-only", full=mode == "full",
            dry_run=dry_run, keep_token_usage=keep_token_usage,
        )
        if dry_run:
            _check_inactive()
            if (_PATHS.pre_migration_root / ".sem-clean.lock").exists():
                raise ValueError("Another cleanup is in progress.")
            owner = read_workspace_lock(_PATHS.pre_migration_root)
            if owner:
                raise ValueError(f"Workspace is locked: {describe_workspace_lock_owner(owner)}")
            return _execute_clean(args)
        if (_PATHS.pre_migration_root / ".sem-clean.lock").exists():
            raise ValueError("A legacy cleanup lock exists; verify that cleanup has stopped before removing it.")
        cleanup_lock = acquire_workspace_lock(_PATHS.pre_migration_root, "clean")
        _check_inactive()
        _archive_traceability(mode)
        return _execute_clean(args)
    except (OSError, ValueError, WorkspaceLockError, yaml.YAMLError) as exc:
        print(f"mg: clean failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if cleanup_lock is not None:
            cleanup_lock.release()
        ROOT, WORKSPACE, _PATHS = previous
        if old_workspace is None:
            os.environ.pop("SEM_WORKSPACE_ROOT", None)
        else:
            os.environ["SEM_WORKSPACE_ROOT"] = old_workspace


def _archive_traceability(mode: str) -> None:
    """Keep a copy of per-submodule traceability in output/logs/history before output/ is cleaned."""
    try:
        from headless_engine import HeadlessMigrator
        from traceability import archive_snapshot

        target = archive_snapshot(HeadlessMigrator(ROOT), _workspace_path("output"), reason=f"clean --{mode}")
    except BEST_EFFORT as exc:  # noqa: BLE001 - archiving must never block a clean
        print(f"mg: warning: traceability not archived: {exc}", file=sys.stderr)
        return
    if target is not None:
        print(f"traceability archived: {_label(target)}")


def _execute_clean(args: SimpleNamespace) -> int:

    dry = args.dry_run
    prefix = "[DRY-RUN] " if dry else ""
    removed = 0
    warnings: List[str] = []

    print(f"{prefix}workspace: {WORKSPACE}")
    print(f"{prefix}=== output ===")
    output_actions = (
        _collect_generated_only(dry, keep_token_usage=args.keep_token_usage, warnings=warnings)
        if args.generated_only
        else _collect_output(dry, warnings=warnings)
    )
    for action, label in output_actions:
        print(f"  {action}: {label}")
        if not action.startswith("skip"):
            removed += 1

    # Rename the remote branch first: Clean resets the output repository setup, so the
    # next migration must start on a new branch instead of reusing this one.
    if _PATHS is not None:
        try:
            from output_git import OutputGitError, archive_output_branch
            if dry:
                print("  archive: remote output branch -> <branch>-fail-<timestamp> (if it exists)")
            else:
                archived = archive_output_branch(ROOT, _PATHS)
                if archived:
                    print(f"  rename: remote branch -> {archived}")
                    removed += 1
        except (ImportError, OSError, OutputGitError, yaml.YAMLError) as exc:
            warnings.append(f"output-git branch archive: {exc}")

    # The destination-Git clone mirrors the wiped generated code: drop it (and the
    # pending-push marker) so the next migration reattaches the repository.
    if not dry and _PATHS is not None:
        try:
            from output_git import cleanup_output_git
            if cleanup_output_git(_PATHS):
                print("  remove: output-git clone")
                removed += 1
        except (ImportError, OSError) as exc:
            warnings.append(f"output-git clone: {exc}")

    if args.full:
        print(f"\n{prefix}=== unused source files ===")
        for action, label in _collect_full(dry):
            print(f"  {action}: {label}")
            removed += 1

    if dry:
        print("  reset setup: source repository/branch and output repository if configured")
    elif not warnings:
        from project_setup import clear_setup_ssh_fields

        try:
            cleared = clear_setup_ssh_fields(ROOT)
        except (OSError, ValueError) as exc:
            print(f"[clean] Cannot clear Setup SSH fields: {exc}")
            return 1
        if cleared:
            print(f"  clear setup SSH: {', '.join(cleared)}")

    # Recreate placeholder dirs so git doesn't complain
    if not dry:
        for rel in ("output",):
            _recreate_placeholder(rel, dry)

    if warnings:
        print("\n[clean] Warnings (cleanup is incomplete):", file=sys.stderr)
        for w in warnings:
            print(w, file=sys.stderr)

    verb = "Would remove" if dry else "Processed removal of" if warnings else "Removed"
    print(f"\n{prefix}{verb} {removed} item(s).")
    if dry:
        print("Run without --dry-run to apply.")
    return 1 if warnings else 0


if __name__ == "__main__":
    raise SystemExit(main())
