"""Tests for the workspace module (MigrationPaths + WorkspaceValidator).

Covers the acceptance criteria:
  1.  Local workspace  — paths resolve relative to project_root
  2.  External root    — workspace_root overridden via config dict
  3.  Restart safety   — artefacts survive process restart
  4.  Non-writable     — validator reports clear error
  5.  Path traversal   — safe_child / safe_component prevent escaping workspace
  6.  Two migrations   — isolated via distinct workspace roots
  7.  Separate runtime — runtime_root != workspace_root
  8.  CodeGraph paths  — derive from MigrationPaths, not hardcoded strings
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from workspace import MigrationPaths, WorkspaceMode, WorkspaceValidator

# ─────────────────────────────────────────────────────────────────────────────
# Test 1 — Local workspace (default)
# ─────────────────────────────────────────────────────────────────────────────

def test_local_workspace_default_paths(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path)

    assert paths.workspace_root == tmp_path
    assert paths.project_root == tmp_path
    assert paths.input_root == tmp_path / "input"
    assert paths.legacy_code == tmp_path / "input" / "code"
    assert paths.legacy_libraries == tmp_path / "input" / "code" / "libs"
    assert paths.migrated_libraries == tmp_path / "input" / "libs"
    assert paths.documentation == tmp_path / "input" / "documentation"
    assert paths.output_root == tmp_path / "output"
    assert paths.generated_root == tmp_path / "output" / "generated"
    assert paths.state_root == tmp_path / "output" / "generated" / ".migration-state"
    assert paths.logs_root == tmp_path / "output" / "logs"
    assert paths.pre_migration_root == tmp_path / "pre-migration"
    assert paths.migration_context_path == tmp_path / "pre-migration" / "migration-context.json"
    assert paths.selection_path == tmp_path / "pre-migration" / "selected-input-mode.json"
    assert paths.mode() == WorkspaceMode.LOCAL


def test_local_named_accessors(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path)

    assert paths.specs_dir("mod1", "sub1") == tmp_path / "output" / "generated" / "specs" / "mod1" / "sub1"
    assert paths.reports_dir("mod1", "sub1") == tmp_path / "output" / "generated" / "reports" / "mod1" / "sub1"
    assert paths.run_log_dir("run-001") == tmp_path / "output" / "logs" / "runs" / "run-001"
    assert paths.module_logs_root == tmp_path / "output" / "logs" / "modules"


def test_legacy_logs_root_config_is_ignored(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path, {"paths": {"logs_root": str(tmp_path / "logs")}})

    assert paths.logs_root == tmp_path / "output" / "logs"
    assert paths.run_log_dir("run-1") == tmp_path / "output" / "logs" / "runs" / "run-1"
    assert paths.run_status_dir("run-001") == tmp_path / "output" / "run-status" / "run-001"


# ─────────────────────────────────────────────────────────────────────────────
# Test 2 — External root configured via storage section
# ─────────────────────────────────────────────────────────────────────────────

def test_external_workspace_root_via_config(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    paths = MigrationPaths(
        tmp_path / "app",  # project_root (app code dir)
        {"storage": {"workspace_root": str(workspace_dir)}},
    )

    assert paths.workspace_root == workspace_dir
    assert paths.input_root == workspace_dir / "input"
    assert paths.output_root == workspace_dir / "output"
    assert paths.logs_root == workspace_dir / "output" / "logs"
    assert paths.pre_migration_root == workspace_dir / "pre-migration"
    assert paths.mode() == WorkspaceMode.EXTERNAL


def test_external_workspace_root_via_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace_dir = tmp_path / "pvc-workspace"
    workspace_dir.mkdir()
    monkeypatch.setenv("SEM_WORKSPACE_ROOT", str(workspace_dir))

    paths = MigrationPaths(tmp_path / "app")

    assert paths.workspace_root == workspace_dir
    assert paths.output_root == workspace_dir / "output"
    assert paths.mode() == WorkspaceMode.EXTERNAL


def test_individual_paths_override_derived_defaults(tmp_path: Path) -> None:
    state_dir = tmp_path / "custom-state"
    paths = MigrationPaths(
        tmp_path,
        {"paths": {"state_root": str(state_dir)}},
    )
    assert paths.state_root == state_dir
    # Other paths still derive from workspace_root
    assert paths.output_root == tmp_path / "output"


def test_library_paths_follow_code_root_and_allow_independent_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SEM_LEGACY_CODE_ROOT", str(tmp_path / "input" / "code" / "app"))
    paths = MigrationPaths(tmp_path)
    assert paths.legacy_libraries == tmp_path / "input" / "code" / "app" / "libs"
    assert paths.migrated_libraries == tmp_path / "input" / "libs"

    monkeypatch.setenv("SEM_LEGACY_LIBS_ROOT", str(tmp_path / "shared" / "legacy"))
    monkeypatch.setenv("SEM_MIGRATED_LIBS_ROOT", str(tmp_path / "shared" / "migrated"))
    overridden = MigrationPaths(tmp_path)
    assert overridden.legacy_libraries == tmp_path / "shared" / "legacy"
    assert overridden.migrated_libraries == tmp_path / "shared" / "migrated"


# ─────────────────────────────────────────────────────────────────────────────
# Test 3 — Restart safety: artefacts persist across re-construction
# ─────────────────────────────────────────────────────────────────────────────

def test_restart_safety(tmp_path: Path) -> None:
    # "Process A" writes an artefact
    paths_a = MigrationPaths(tmp_path)
    artefact = paths_a.specs_dir("MyModule", "MySubmodule") / "task-pack.md"
    artefact.parent.mkdir(parents=True, exist_ok=True)
    artefact.write_text("# Task pack", encoding="utf-8")

    # "Process B" constructs new MigrationPaths and resolves same artefact
    paths_b = MigrationPaths(tmp_path)
    assert paths_b.specs_dir("MyModule", "MySubmodule") == paths_a.specs_dir("MyModule", "MySubmodule")
    assert (paths_b.specs_dir("MyModule", "MySubmodule") / "task-pack.md").read_text() == "# Task pack"


# ─────────────────────────────────────────────────────────────────────────────
# Test 4 — Non-writable workspace
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.skipif(os.getuid() == 0, reason="root bypasses filesystem permissions")
def test_non_writable_workspace(tmp_path: Path) -> None:
    readonly_dir = tmp_path / "readonly"
    readonly_dir.mkdir()
    readonly_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)  # r-x: no write

    paths = MigrationPaths(readonly_dir)
    validator = WorkspaceValidator(paths)
    status = validator.validate()

    assert not status.ok
    assert any("not writable" in e.lower() or "cannot create" in e.lower() for e in status.errors)

    # Restore permissions so pytest cleanup works
    readonly_dir.chmod(stat.S_IRWXU)


# ─────────────────────────────────────────────────────────────────────────────
# Test 5 — Path traversal prevention
# ─────────────────────────────────────────────────────────────────────────────

def test_safe_component_strips_traversal() -> None:
    # Slashes are replaced; dots are kept (allows names like "MyModule.v2")
    result = MigrationPaths.safe_component("../../etc/passwd")
    # No path separator may survive
    assert "/" not in result and "\\" not in result
    # The result must not start with ".." as a traversal sequence after joining
    # (safe_child provides the second layer of defence via resolve+relative_to)
    assert MigrationPaths.safe_component("../secrets") == ".._secrets"
    assert MigrationPaths.safe_component("normal-name") == "normal-name"
    assert MigrationPaths.safe_component("") == "unnamed"
    assert MigrationPaths.safe_component("   ") == "unnamed"
    # Slashes within name are replaced
    assert "/" not in MigrationPaths.safe_component("a/b/c")


def test_safe_child_blocks_traversal(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path)

    # Safe child within workspace root is fine
    safe = paths.safe_child("subdir", "file.txt")
    safe.relative_to(tmp_path)  # Should not raise

    # Traversal attempt must raise
    with pytest.raises(ValueError, match="Path traversal"):
        paths.safe_child("..", "..", "etc", "passwd")


# ─────────────────────────────────────────────────────────────────────────────
# Test 6 — Two migrations are isolated
# ─────────────────────────────────────────────────────────────────────────────

def test_two_migrations_are_isolated(tmp_path: Path) -> None:
    ws_a = tmp_path / "migration-alpha"
    ws_b = tmp_path / "migration-beta"
    ws_a.mkdir()
    ws_b.mkdir()

    paths_a = MigrationPaths(ws_a)
    paths_b = MigrationPaths(ws_b)

    # Write to migration-alpha
    spec_a = paths_a.specs_dir("Mod", "Sub") / "pack.md"
    spec_a.parent.mkdir(parents=True, exist_ok=True)
    spec_a.write_text("alpha", encoding="utf-8")

    # migration-beta sees nothing from alpha
    spec_b = paths_b.specs_dir("Mod", "Sub") / "pack.md"
    assert not spec_b.exists()

    # Paths do not overlap
    assert paths_a.output_root != paths_b.output_root
    assert paths_a.state_root != paths_b.state_root


# ─────────────────────────────────────────────────────────────────────────────
# Test 7 — Separate runtime root
# ─────────────────────────────────────────────────────────────────────────────

def test_separate_runtime_root(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "workspace"
    runtime_dir = tmp_path / "runtime"

    paths = MigrationPaths(
        tmp_path,
        {
            "storage": {
                "workspace_root": str(workspace_dir),
                "runtime_root": str(runtime_dir),
            }
        },
    )

    assert paths.workspace_root == workspace_dir
    assert paths.runtime_root == runtime_dir
    assert paths.runtime_root != paths.workspace_root
    assert paths.codegraph_root == workspace_dir / "pre-migration/codegraph"
    # Workspace paths are still under workspace_root
    assert paths.output_root == workspace_dir / "output"


def test_runtime_root_via_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_dir = tmp_path / "ephemeral"
    runtime_dir.mkdir()
    monkeypatch.setenv("SEM_RUNTIME_ROOT", str(runtime_dir))

    paths = MigrationPaths(tmp_path)

    assert paths.runtime_root == runtime_dir
    assert paths.codegraph_root == tmp_path / "pre-migration/codegraph"


# ─────────────────────────────────────────────────────────────────────────────
# Test 8 — CodeGraph paths derive from MigrationPaths
# ─────────────────────────────────────────────────────────────────────────────

def test_codegraph_projects_default_local(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path)
    assert paths.graph_project("legacy") == tmp_path / "pre-migration/codegraph/legacy"
    assert paths.graph_project("target") == tmp_path / "pre-migration/codegraph/target"


def test_codegraph_root_custom_via_paths_key(tmp_path: Path) -> None:
    cg_dir = tmp_path / "cg-index"
    paths = MigrationPaths(tmp_path, {"paths": {"codegraph_root": str(cg_dir)}})
    assert paths.graph_project("legacy") == cg_dir / "legacy"
    assert paths.graph_project("target") == cg_dir / "target"


def test_codegraph_root_has_only_two_projects(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path)
    assert {paths.graph_project(name).name for name in ("legacy", "target")} == {"legacy", "target"}


# ─────────────────────────────────────────────────────────────────────────────
# WorkspaceValidator — happy path
# ─────────────────────────────────────────────────────────────────────────────

def test_validator_ok_for_writable_dir(tmp_path: Path) -> None:
    paths = MigrationPaths(tmp_path)
    validator = WorkspaceValidator(paths)
    status = validator.validate()

    assert status.ok, status.errors
    assert str(status) == f"Workspace READY [local] root={tmp_path}"


def test_validator_creates_missing_root(tmp_path: Path) -> None:
    new_root = tmp_path / "new-workspace"
    paths = MigrationPaths(new_root)
    validator = WorkspaceValidator(paths)
    status = validator.validate()

    assert status.ok, status.errors
    assert new_root.is_dir()
