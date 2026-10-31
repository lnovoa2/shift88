"""Tests for HeadlessMigrator.import_inputs_from_git.

Git must contain ``code`` and ``db``. Documentation can be provided locally;
conflicting sources require an explicit choice before any input is replaced.
Cloning is mocked so no git/network access is required.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import List

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from mg import HeadlessMigrator
from workspace import MigrationPaths


def _make_engine(project_root: Path) -> HeadlessMigrator:
    (project_root / "input").mkdir(parents=True, exist_ok=True)
    # Build a minimal engine without loading runtime config: import_inputs_from_git
    # only needs ``self.paths``.
    engine = HeadlessMigrator.__new__(HeadlessMigrator)
    engine.paths = MigrationPaths(project_root)
    return engine


def _fake_clone_factory(monkeypatch, folders: List[str]):
    """Patch input_importer.clone_repository to materialize *folders* at dest."""

    def _fake_clone(url, branch, destination, workspace_root, timeout=300, progress_callback=None):
        dest = Path(destination)
        dest.mkdir(parents=True, exist_ok=True)
        for name in folders:
            folder = dest / name
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{name}.txt").write_text(f"content of {name}", encoding="utf-8")

    monkeypatch.setattr("input_importer.clone_repository", _fake_clone)


def test_imports_all_three_folders(tmp_path: Path, monkeypatch) -> None:
    engine = _make_engine(tmp_path)
    _fake_clone_factory(monkeypatch, ["code", "db", "documentation"])

    events: List[tuple] = []
    results = engine.import_inputs_from_git(
        "git@example.com:org/repo.git", "main",
        progress_callback=lambda label, pct: events.append((label, pct)),
    )

    assert (tmp_path / "input" / "code" / "code.txt").read_text(encoding="utf-8") == "content of code"
    assert (tmp_path / "input" / "db" / "db.txt").read_text(encoding="utf-8") == "content of db"
    assert (tmp_path / "input" / "documentation" / "documentation.txt").read_text(encoding="utf-8") == "content of documentation"

    types = {r["type"] for r in results}
    assert types == {"code", "db", "docs"}
    assert events[0][1] == 0
    assert events[-1] == ("Completed", 100)


@pytest.mark.parametrize("missing", ["code", "db"])
def test_missing_folder_raises_and_copies_nothing(tmp_path: Path, monkeypatch, missing: str) -> None:
    present = [f for f in ("code", "db", "documentation") if f != missing]
    engine = _make_engine(tmp_path)
    _fake_clone_factory(monkeypatch, present)

    with pytest.raises(ValueError, match=missing):
        engine.import_inputs_from_git("git@example.com:org/repo.git", "main")

    for name in ("code", "db", "documentation"):
        assert not (tmp_path / "input" / name).exists()


def test_only_one_folder_present_copies_nothing(tmp_path: Path, monkeypatch) -> None:
    engine = _make_engine(tmp_path)
    _fake_clone_factory(monkeypatch, ["code"])

    with pytest.raises(ValueError):
        engine.import_inputs_from_git("git@example.com:org/repo.git", "main")

    assert not (tmp_path / "input" / "code").exists()
    assert not (tmp_path / "input" / "db").exists()
    assert not (tmp_path / "input" / "documentation").exists()


def test_progress_callback_optional(tmp_path: Path, monkeypatch) -> None:
    engine = _make_engine(tmp_path)
    _fake_clone_factory(monkeypatch, ["code", "db", "documentation"])
    results = engine.import_inputs_from_git("git@example.com:org/repo.git", "main")
    assert len(results) == 3


def test_empty_git_documentation_preserves_external_docs(tmp_path: Path, monkeypatch) -> None:
    engine = _make_engine(tmp_path)
    for name in ("code", "db", "documentation"):
        target = tmp_path / "input" / name
        target.mkdir()
        (target / "existing.md").write_text("Existing evidence")

    def clone(url, branch, destination, workspace_root, progress_callback=None):
        for name in ("code", "db", "documentation"):
            target = destination / name
            target.mkdir(parents=True)
            (target / ".gitkeep").touch()

    monkeypatch.setattr("input_importer.clone_repository", clone)
    engine.import_inputs_from_git("git@example.com:org/repo.git", "main")
    assert (tmp_path / "input/documentation/existing.md").read_text() == "Existing evidence"


@pytest.mark.parametrize("policy", [None, "keep", "replace"])
def test_documentation_conflict_requires_explicit_choice(tmp_path: Path, monkeypatch, policy) -> None:
    engine = _make_engine(tmp_path)
    local = tmp_path / "input/documentation"
    local.mkdir()
    (local / "local.md").write_text("# Local specification")
    _fake_clone_factory(monkeypatch, ["code", "db", "documentation"])
    if policy is None:
        with pytest.raises(ValueError, match="Choose whether"):
            engine.import_inputs_from_git("git@example.com:org/repo.git", "main")
        assert not (tmp_path / "input/code").exists()
    else:
        engine.import_inputs_from_git("git@example.com:org/repo.git", "main", documentation_policy=policy)
        assert (local / "local.md").exists() == (policy == "keep")
        assert (local / "documentation.txt").exists() == (policy == "replace")


def test_git_without_documentation_uses_local_docs(tmp_path: Path, monkeypatch) -> None:
    engine = _make_engine(tmp_path)
    local = tmp_path / "input/documentation"
    local.mkdir()
    (local / "local.md").write_text("# Specification")
    _fake_clone_factory(monkeypatch, ["code", "db"])
    progress = []
    engine.import_inputs_from_git("git@example.com:org/repo.git", "main", lambda label, pct: progress.append(pct))
    assert (local / "local.md").exists()
    assert progress == sorted(progress)
    assert progress[-1] == 100


def test_no_documentation_anywhere_cancels_without_copying(tmp_path: Path, monkeypatch) -> None:
    engine = _make_engine(tmp_path)
    _fake_clone_factory(monkeypatch, ["code", "db"])
    with pytest.raises(ValueError, match="No processable documentation"):
        engine.import_inputs_from_git("git@example.com:org/repo.git", "main")
    assert not (tmp_path / "input/code").exists()


def test_copy_failure_restores_all_inputs(tmp_path: Path, monkeypatch) -> None:
    import shutil

    engine = _make_engine(tmp_path)
    for folder in ("code", "db", "documentation"):
        target = tmp_path / "input" / folder
        target.mkdir()
        (target / "original.md").write_text("original")
    _fake_clone_factory(monkeypatch, ["code", "db", "documentation"])
    copy = shutil.copy2

    def fail_db(source, target):
        if Path(source).name == "db.txt":
            raise OSError("disk full")
        return copy(source, target)

    monkeypatch.setattr(shutil, "copy2", fail_db)
    with pytest.raises(shutil.Error, match="disk full"):
        engine.import_inputs_from_git("git@example.com:org/repo.git", "main", documentation_policy="replace")
    for folder in ("code", "db", "documentation"):
        assert (tmp_path / "input" / folder / "original.md").read_text() == "original"


def test_destination_folders_are_never_renamed(tmp_path: Path, monkeypatch) -> None:
    engine = _make_engine(tmp_path)
    code = tmp_path / "input" / "code"
    code.mkdir()
    (code / "old.txt").write_text("old", encoding="utf-8")
    (tmp_path / "input" / "documentation").mkdir()
    (tmp_path / "input" / "documentation" / "a.md").write_text("# doc", encoding="utf-8")
    _fake_clone_factory(monkeypatch, ["code", "db"])
    renamed: List[Path] = []
    real_rename = Path.rename

    def spy(self, target):
        if self == code:
            renamed.append(self)
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", spy)
    engine.import_inputs_from_git("git@example.com:org/repo.git", "main")

    assert renamed == []
    assert not (code / "old.txt").exists()
    assert (code / "code.txt").exists()
    assert not (code / ".git-import-bak").exists()


def test_permission_error_restores_inputs_with_clear_message(tmp_path: Path, monkeypatch) -> None:
    engine = _make_engine(tmp_path)
    code = tmp_path / "input" / "code"
    code.mkdir()
    (code / "old.txt").write_text("old", encoding="utf-8")
    (tmp_path / "input" / "documentation").mkdir()
    (tmp_path / "input" / "documentation" / "a.md").write_text("# doc", encoding="utf-8")
    _fake_clone_factory(monkeypatch, ["code", "db"])

    def boom(*args, **kwargs):
        raise PermissionError(13, "Permission denied", "/app/input/code/x")

    monkeypatch.setattr("shutil.copy2", boom)
    with pytest.raises(ValueError, match="Permission denied while writing /app/input/code/x"):
        engine.import_inputs_from_git("git@example.com:org/repo.git", "main")

    assert (code / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (code / ".git-import-bak").exists()
