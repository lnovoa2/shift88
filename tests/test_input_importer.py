"""Tests for input_importer — covers the 14 acceptance criteria from the spec.

Tests do NOT require git to be configured with a remote or network access.
Git clone operations are tested via subprocess mocking.
"""
from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from input_importer import (
    InputImportError,
    clone_repository,
    import_archive,
    list_remote_branches,
)
from workspace import MigrationPaths

# ── Fixtures ──────────────────────────────────────────────────────────────────

def make_zip(path: Path, members: dict[str, str]) -> Path:
    """Create a ZIP at path with {member_name: content} entries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return path


# ── 1-3. Workspace path resolution ───────────────────────────────────────────

def test_input_code_path_resolves(tmp_path: Path) -> None:
    """Criterion 1: input/code resolved via MigrationPaths."""
    paths = MigrationPaths(tmp_path)
    assert paths.legacy_code == tmp_path / "input" / "code"


def test_input_db_path_resolves(tmp_path: Path) -> None:
    """Criterion 2: input/db resolved via MigrationPaths."""
    paths = MigrationPaths(tmp_path)
    assert paths.ddl == tmp_path / "input" / "db"


def test_input_documentation_path_resolves(tmp_path: Path) -> None:
    """Criterion 3: input/documentation resolved via MigrationPaths."""
    paths = MigrationPaths(tmp_path)
    assert paths.documentation == tmp_path / "input" / "documentation"


# ── 4. Branch listing ─────────────────────────────────────────────────────────

LS_REMOTE_OUTPUT = (
    "abc123\trefs/heads/main\n"
    "def456\trefs/heads/develop\n"
    "789abc\trefs/heads/feature/my-feature\n"
    "000000\trefs/tags/v1.0\n"  # tag — must be excluded
)


def test_list_remote_branches_parses_output() -> None:
    """Criterion 4: git ls-remote output is parsed into branch names."""
    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stdout = LS_REMOTE_OUTPUT
    mock_result.stderr = ""

    with patch("subprocess.run", return_value=mock_result):
        branches = list_remote_branches("git@github.com:org/repo.git")

    assert branches == ["main", "develop", "feature/my-feature"]
    # Tags must not appear
    assert "v1.0" not in branches


def test_list_remote_branches_invalid_url() -> None:
    """Criterion 4: non-SSH URLs are rejected before calling git."""
    with pytest.raises(InputImportError, match="SSH"):
        list_remote_branches("https://github.com/org/repo.git")


# ── 5. Clone selected branch ──────────────────────────────────────────────────

def test_clone_selected_branch(tmp_path: Path) -> None:
    """Criterion 5: clone uses the selected branch and lands in destination."""
    destination = tmp_path / "input" / "code"

    def fake_run(cmd: list[str], **kwargs: Any) -> MagicMock:
        # Simulate git clone by creating expected directory structure
        assert "--branch" in cmd
        branch_idx = cmd.index("--branch")
        assert cmd[branch_idx + 1] == "develop"
        target = Path(cmd[-1])
        (target / "src" / "Main.java").parent.mkdir(parents=True, exist_ok=True)
        (target / "src" / "Main.java").write_text("class Main {}", encoding="utf-8")
        r = MagicMock()
        r.returncode = 0
        r.stdout = ""
        r.stderr = ""
        return r

    with patch("subprocess.run", side_effect=fake_run):
        clone_repository(
            "git@github.com:org/repo.git",
            "develop",
            destination,
            workspace_root=tmp_path,
        )

    assert (destination / "src" / "Main.java").exists()


# ── 6. Clone failure preserves existing code ──────────────────────────────────

def test_clone_failure_preserves_existing_code(tmp_path: Path) -> None:
    """Criterion 6: failed clone leaves the original code directory intact."""
    destination = tmp_path / "input" / "code"
    destination.mkdir(parents=True)
    (destination / "existing.java").write_text("class Existing {}", encoding="utf-8")

    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stdout = ""
    mock_result.stderr = "Permission denied (publickey)"

    with patch("subprocess.run", return_value=mock_result):
        with pytest.raises(InputImportError, match="authentication"):
            clone_repository(
                "git@github.com:org/repo.git",
                "main",
                destination,
                workspace_root=tmp_path,
            )

    assert (destination / "existing.java").exists()


def test_streaming_clone_progress_reads_git_percentages() -> None:
    import sys

    from input_importer import _clone_with_progress

    events = []
    command = [
        sys.executable, "-c",
        "import sys; sys.stderr.write('Receiving objects: 20%\\rReceiving objects: 90%\\rResolving deltas: 100%\\n')",
    ]
    result = _clone_with_progress(command, 5, lambda label, pct: events.append((label, pct)))
    assert result.returncode == 0
    assert len(events) == 3
    assert events[0][1] < events[1][1] < events[2][1]
    assert "Receiving objects (20%)" in events[0][0]


def test_streaming_clone_timeout_terminates_child() -> None:
    import sys

    from input_importer import _clone_with_progress

    with pytest.raises(subprocess.TimeoutExpired):
        _clone_with_progress([sys.executable, "-c", "import time; time.sleep(20)"], 0.1, lambda *_: None)


# ── 7. ZIP with files directly in root ───────────────────────────────────────

def test_zip_flat_files(tmp_path: Path) -> None:
    """Criterion 7: ZIP with files at root → all files land directly in destination."""
    archive = make_zip(
        tmp_path / "doc.zip",
        {
            "architecture.md": "# Architecture",
            "notes.pdf": "%PDF",
        },
    )
    destination = tmp_path / "input" / "documentation"

    import_archive(archive, destination, workspace_root=tmp_path)

    assert (destination / "architecture.md").read_text() == "# Architecture"
    assert (destination / "notes.pdf").read_text() == "%PDF"
    # No extra directory level
    assert not (destination / "doc").exists()


# ── 8. ZIP with single wrapper directory ─────────────────────────────────────

def test_zip_single_wrapper_stripped(tmp_path: Path) -> None:
    """Criterion 8: ZIP with one top-level wrapper dir → wrapper is stripped."""
    archive = make_zip(
        tmp_path / "documentation.zip",
        {
            "doc/architecture.md": "# Architecture",
            "doc/functional/feature.md": "# Feature",
        },
    )
    destination = tmp_path / "input" / "documentation"

    import_archive(archive, destination, workspace_root=tmp_path)

    # Wrapper 'doc/' must be stripped
    assert (destination / "architecture.md").exists()
    assert (destination / "functional" / "feature.md").exists()
    # 'doc' must not appear as a subdirectory
    assert not (destination / "doc").exists()


# ── 9. Same ZIP behavior for database model ──────────────────────────────────

def test_zip_db_single_wrapper_stripped(tmp_path: Path) -> None:
    """Criterion 9: ZIP wrapper stripping works identically for input/db."""
    archive = make_zip(
        tmp_path / "db-model.zip",
        {
            "database/schema.sql": "CREATE TABLE t (id INT);",
            "database/views.sql": "CREATE VIEW v AS SELECT 1;",
        },
    )
    destination = tmp_path / "input" / "db"
    destination.mkdir(parents=True)
    (destination / "none.db").write_bytes(b"")

    import_archive(archive, destination, workspace_root=tmp_path)

    assert (destination / "schema.sql").read_text() == "CREATE TABLE t (id INT);"
    assert (destination / "views.sql").read_text() == "CREATE VIEW v AS SELECT 1;"
    assert not (destination / "database").exists()


# ── 10. Zip Slip prevention ───────────────────────────────────────────────────

def test_zip_slip_rejected(tmp_path: Path) -> None:
    """Criterion 10: ZIP with path traversal entry is rejected."""
    archive = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../../etc/passwd", "root:x:0:0:root:/root:/bin/bash")

    destination = tmp_path / "input" / "documentation"

    with pytest.raises(InputImportError, match="[Zz]ip [Ss]lip"):
        import_archive(archive, destination, workspace_root=tmp_path)


# ── 11. Successful DB import removes none.db ─────────────────────────────────

def test_db_import_removes_none_db(tmp_path: Path) -> None:
    """Criterion 11: none.db sentinel is removed after a successful import."""
    destination = tmp_path / "input" / "db"
    destination.mkdir(parents=True)
    (destination / "none.db").write_bytes(b"")

    archive = make_zip(
        tmp_path / "db.zip",
        {"schema.sql": "CREATE TABLE orders (id INT);"},
    )

    import_archive(archive, destination, workspace_root=tmp_path)

    assert (destination / "schema.sql").exists()
    assert not (destination / "none.db").exists()


# ── 12. Failed DB import preserves none.db ───────────────────────────────────

def test_db_import_failure_preserves_none_db(tmp_path: Path) -> None:
    """Criterion 12: none.db is preserved when the import fails."""
    destination = tmp_path / "input" / "db"
    destination.mkdir(parents=True)
    none_db = destination / "none.db"
    none_db.write_bytes(b"sentinel")

    # Invalid (corrupt) ZIP
    bad_archive = tmp_path / "corrupt.zip"
    bad_archive.write_bytes(b"this is not a zip file")

    with pytest.raises(InputImportError):
        import_archive(bad_archive, destination, workspace_root=tmp_path)

    assert none_db.exists()
    assert none_db.read_bytes() == b"sentinel"


# ── 13. Local workspace ───────────────────────────────────────────────────────

def test_workspace_local_paths(tmp_path: Path) -> None:
    """Criterion 13: paths resolve correctly in local workspace mode."""
    paths = MigrationPaths(tmp_path)
    # All three input paths are under workspace_root/input/
    assert paths.legacy_code.is_relative_to(paths.workspace_root)
    assert paths.ddl.is_relative_to(paths.workspace_root)
    assert paths.documentation.is_relative_to(paths.workspace_root)
    # No cloud/absolute path leaks
    assert str(paths.legacy_code).startswith(str(tmp_path))


# ── 14. External / persistent workspace ──────────────────────────────────────

def test_workspace_external_paths(tmp_path: Path) -> None:
    """Criterion 14: paths resolve correctly when workspace_root is an external mount."""
    external_ws = tmp_path / "persistent-volume" / "MIG-001"
    external_ws.mkdir(parents=True)
    project_root = tmp_path / "app"
    project_root.mkdir()

    paths = MigrationPaths(
        project_root,
        {"storage": {"workspace_root": str(external_ws)}},
    )

    assert paths.workspace_root == external_ws
    assert paths.legacy_code == external_ws / "input" / "code"
    assert paths.ddl == external_ws / "input" / "db"
    assert paths.documentation == external_ws / "input" / "documentation"
    # Paths must not reference the project_root
    assert str(paths.legacy_code).startswith(str(external_ws))
