"""Tests for scripts/project_setup.py (editable name/slug + output repository)."""

from __future__ import annotations

import json
from pathlib import Path

import config_store as _config_store
import pytest
from project_setup import (
    get_project_setup,
    is_ssh_url,
    save_project_setup,
    validate_project_setup,
)

RUNTIME_YAML = """\
product: sem

output:
  # Optional destination Git repository.
  git:
    enabled: true
    # SSH URL of the destination repository
    repository: git@gitlab.com:old/app.git
    branch: ""
    push: true

logging:
  tool_logs_path: "logs"
"""


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("SEM_RUNTIME_CONFIG", raising=False)
    (tmp_path / "orchestration").mkdir()
    (tmp_path / "orchestration" / "runtime.config.yaml").write_text(RUNTIME_YAML, encoding="utf-8")
    (tmp_path / "project.config.json").write_text(json.dumps({
        "project": {"name": "old-project", "slug": "old-project", "package_base": "com.example"},
        "target_stack": {"active": "java_angular"},
    }, indent=2) + "\n", encoding="utf-8")
    return tmp_path


def _yaml(root: Path) -> str:
    return (root / "orchestration" / "runtime.config.yaml").read_text(encoding="utf-8")


def test_get_project_setup_reads_both_files(project: Path) -> None:
    assert get_project_setup(project) == {
        "name": "old-project",
        "slug": "old-project",
        "active_app": "",
        "repository": "git@gitlab.com:old/app.git",
    }


def test_source_repo_persists_and_is_independent_of_lock(project: Path) -> None:
    from project_setup import get_source_repo, project_setup_status, save_source_repo

    assert get_source_repo(project) == {"repository": "", "branch": ""}
    save_source_repo(project, "git@h:o/src.git", "develop")
    assert get_source_repo(project) == {"repository": "git@h:o/src.git", "branch": "develop"}
    status = project_setup_status(project)
    assert (status["source_repository"], status["source_branch"]) == ("git@h:o/src.git", "develop")
    data = json.loads((project / "project.config.json").read_text(encoding="utf-8"))
    assert data["project"]["name"] == "old-project" and data["target_stack"] == {"active": "java_angular"}
    save_source_repo(project, branch="main")
    assert get_source_repo(project) == {"repository": "git@h:o/src.git", "branch": "main"}
    with pytest.raises(ValueError):
        save_source_repo(project, "https://github.com/org/repo.git")


def test_clean_clears_only_setup_ssh_fields(project: Path) -> None:
    from project_setup import clear_setup_ssh_fields, get_source_repo, save_source_repo

    save_source_repo(project, "git@h:o/src.git", "develop")
    json_path = project / "project.config.json"
    yaml_path = project / "orchestration/runtime.config.yaml"
    inodes = (json_path.stat().st_ino, yaml_path.stat().st_ino)

    assert clear_setup_ssh_fields(project) == ["source repository", "source branch", "output repository"]
    assert get_source_repo(project) == {"repository": "", "branch": ""}
    assert get_project_setup(project) == {
        "name": "old-project", "slug": "old-project", "active_app": "",
        "repository": ""
    }
    assert json.loads(json_path.read_text(encoding="utf-8"))["target_stack"] == {"active": "java_angular"}
    assert "# SSH URL of the destination repository" in _yaml(project)
    assert (json_path.stat().st_ino, yaml_path.stat().st_ino) == inodes
    assert clear_setup_ssh_fields(project) == []


def test_save_updates_name_slug_and_keeps_other_fields(project: Path) -> None:
    before = (project / "project.config.json").read_text(encoding="utf-8")
    result = save_project_setup(project, name="Test Project", slug="test-project")
    data = _config_store.load_project_config(project)
    assert data["project"] == {"name": "Test Project", "slug": "test-project", "package_base": "com.example"}
    assert data["target_stack"] == {"active": "java_angular", "active_app": None}
    assert result["changed"] == ["name", "slug"]
    # The values live in the database; the static files are not rewritten.
    assert (project / "project.config.json").read_text(encoding="utf-8") == before
    assert _yaml(project) == RUNTIME_YAML


def test_save_repository_is_stored_in_the_database(project: Path) -> None:
    new_repo = "git@git.example.com:acme/migration/sem.git"
    save_project_setup(project, repository=new_repo)
    assert _yaml(project) == RUNTIME_YAML
    assert get_project_setup(project)["repository"] == new_repo
    assert _config_store.get_setting(project, "runtime", "output.git.repository") == new_repo


def test_save_repository_can_be_cleared(project: Path) -> None:
    save_project_setup(project, repository="")
    assert get_project_setup(project)["repository"] == ""


def test_save_repository_works_without_an_output_block(project: Path) -> None:
    path = project / "orchestration" / "runtime.config.yaml"
    path.write_text("product: sem\n# keep me\n", encoding="utf-8")
    save_project_setup(project, repository="ssh://git@host/org/repo.git")
    assert path.read_text(encoding="utf-8") == "product: sem\n# keep me\n"
    assert get_project_setup(project)["repository"] == "ssh://git@host/org/repo.git"


def test_invalid_values_do_not_write(project: Path) -> None:
    before_json = (project / "project.config.json").read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="slug"):
        save_project_setup(project, name="ok", slug="Bad Slug", repository="git@h:o/r.git")
    with pytest.raises(ValueError, match="repository"):
        save_project_setup(project, repository="https://github.com/org/repo.git")
    assert (project / "project.config.json").read_text(encoding="utf-8") == before_json
    assert _yaml(project) == RUNTIME_YAML


def test_runtime_path_honours_env_override(project: Path, tmp_path_factory, monkeypatch) -> None:
    other = tmp_path_factory.mktemp("cfg") / "runtime.yaml"
    other.write_text("output:\n  git:\n    repository: git@a:b/c.git\n", encoding="utf-8")
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(other))
    assert get_project_setup(project)["repository"] == "git@a:b/c.git"
    save_project_setup(project, repository="git@x:y/z.git")
    assert get_project_setup(project)["repository"] == "git@x:y/z.git"
    assert "git@a:b/c.git" in other.read_text(encoding="utf-8")
    assert _yaml(project) == RUNTIME_YAML


@pytest.mark.parametrize("url,ok", [
    ("git@gitlab.com:org/repo.git", True),
    ("ssh://git@gitlab.com/org/repo.git", True),
    ("https://gitlab.com/org/repo.git", False),
    ("git@gitlab.com:org/repo.git\nevil: 1", False),
    ("", False),
])
def test_is_ssh_url(url: str, ok: bool) -> None:
    assert is_ssh_url(url) is ok


def test_validate_project_setup_messages() -> None:
    assert validate_project_setup("App", "app", "") == []
    errors = validate_project_setup("", "", "nope")
    assert len(errors) == 3


def test_save_does_not_touch_the_static_files(project: Path) -> None:
    json_path = project / "project.config.json"
    yaml_path = project / "orchestration" / "runtime.config.yaml"
    before = (json_path.read_bytes(), yaml_path.read_bytes())
    save_project_setup(project, name="Test Project", slug="test-project", repository="git@h:o/new.git")
    assert (json_path.read_bytes(), yaml_path.read_bytes()) == before
    assert get_project_setup(project) == {
        "name": "Test Project", "slug": "test-project", "active_app": "",
        "repository": "git@h:o/new.git"
    }
    assert (project / "output" / "config" / "shift88.db").is_file()


def test_existing_file_values_are_imported_once(project: Path) -> None:
    assert get_project_setup(project)["repository"] == "git@gitlab.com:old/app.git"
    save_project_setup(project, repository="git@h:o/new.git")
    yaml_path = project / "orchestration" / "runtime.config.yaml"
    yaml_path.write_text(RUNTIME_YAML.replace("old/app", "edited/by-hand"), encoding="utf-8")
    assert get_project_setup(project)["repository"] == "git@h:o/new.git"


def _generate_output(project: Path) -> None:
    artefact = project / "output" / "generated" / "backend" / "App.java"
    artefact.parent.mkdir(parents=True)
    artefact.write_text("class App {}", encoding="utf-8")


def test_output_generated_ignores_sentinels(tmp_path: Path) -> None:
    from project_setup import output_generated

    gen = tmp_path / "generated"
    assert output_generated(gen) is False
    (gen / ".migration-state" / "runs").mkdir(parents=True)
    (gen / ".migration-state" / "runs" / "x.json").write_text("{}", encoding="utf-8")
    (gen / ".gitkeep").touch()
    assert output_generated(gen) is False
    (gen / "specs").mkdir()
    assert output_generated(gen) is False
    (gen / "specs" / "a.md").write_text("x", encoding="utf-8")
    assert output_generated(gen) is True


def _index_docs(root: Path) -> None:
    index = root / "pre-migration" / "documentation-index"
    index.mkdir(parents=True, exist_ok=True)
    (index / "canonical-model.json").write_text("{}", encoding="utf-8")


def test_status_requires_docs_and_repository(project: Path) -> None:
    from project_setup import project_setup_status

    status = project_setup_status(project)
    assert status["locked"] is False and status["start_allowed"] is False
    assert status["missing"] == ["documentation not validated"]
    _index_docs(project)
    save_project_setup(project, repository="")
    status = project_setup_status(project)
    assert status["missing"] == ["output repository is required"] and status["start_allowed"] is False
    save_project_setup(project, repository="git@h:o/r.git")
    assert project_setup_status(project)["start_allowed"] is True


def test_locked_after_output_generated(project: Path) -> None:
    from project_setup import ProjectSetupLocked, project_setup_status

    _generate_output(project)
    status = project_setup_status(project)
    assert status["locked"] is True and status["start_allowed"] is True and status["missing"] == []
    before = (project / "project.config.json").read_text(encoding="utf-8")
    with pytest.raises(ProjectSetupLocked, match="mg clean --generated-only"):
        save_project_setup(project, name="Other", slug="other")
    assert (project / "project.config.json").read_text(encoding="utf-8") == before
    assert _yaml(project) == RUNTIME_YAML
    assert save_project_setup(project, name="old-project")["changed"] == []


def test_mg_project_parser() -> None:
    from mg import build_parser

    args = build_parser().parse_args(["project", "set", "--name", "X", "--repository", "git@h:o/r.git"])
    assert (args.command, args.project_command) == ("project", "set")
    assert (args.name, args.slug, args.repository) == ("X", None, "git@h:o/r.git")


def test_mg_project_set_and_show(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from mg import HeadlessMigrator, MgError

    migrator = HeadlessMigrator(project)
    assert migrator.project_set("Test Project", "test-project", "git@h:o/r.git") == 0
    assert migrator.project_show(as_json=True) == 0
    shown = json.loads(capsys.readouterr().out.split("\n", 1)[1])
    assert {k: shown[k] for k in ("name", "slug", "repository")} == {
        "name": "Test Project", "slug": "test-project", "repository": "git@h:o/r.git"}
    assert shown["locked"] is False and shown["start_allowed"] is False
    with pytest.raises(MgError):
        migrator.project_set(None, "Not Valid", None)
    with pytest.raises(MgError):
        migrator.project_set(None, None, None)
    _generate_output(project)
    with pytest.raises(MgError, match="Locked"):
        migrator.project_set("Other", None, None)

# ── Output layout (code/ and doc/) ──────────────────────────────────────────────

def test_output_layout_defaults_to_nothing_published(project: Path) -> None:
    from project_setup import get_output_layout

    assert get_output_layout(project) == {"code": [], "doc": []}


def test_output_layout_save_roundtrip_and_status(project: Path) -> None:
    from project_setup import get_output_layout, project_setup_status, save_output_layout

    generated = project / "output" / "generated"
    result = save_output_layout(project, {"code": ["frontend", "backend"], "doc": ["specs"]}, generated_root=generated)
    assert result["changed"] is True
    assert get_output_layout(project) == {"code": ["backend", "frontend"], "doc": ["specs"]}
    assert save_output_layout(project, {"code": ["backend", "frontend"], "doc": ["specs"]},
                              generated_root=generated)["changed"] is False
    status = project_setup_status(project, generated)
    assert status["output_layout"]["doc"] == ["specs"]
    assert {"backend", "frontend", "specs", "reports"} <= set(status["available_output_dirs"])
    # other project.config.json content is preserved
    assert json.loads((project / "project.config.json").read_text(encoding="utf-8"))["project"]["slug"]


@pytest.mark.parametrize("layout", [
    {"code": ["../etc"]}, {"code": ["a/b"]}, {"doc": [".migration-state"]},
    {"code": ["backend"], "doc": ["backend"]}, {"other": ["x"]}, {"code": "backend"},
])
def test_output_layout_rejects_invalid(project: Path, layout: dict) -> None:
    from project_setup import save_output_layout

    with pytest.raises(ValueError):
        save_output_layout(project, layout, generated_root=project / "output" / "generated")


def test_output_layout_locked_after_generation(project: Path) -> None:
    from project_setup import ProjectSetupLocked, get_output_layout, save_output_layout

    generated = project / "output" / "generated"
    save_output_layout(project, {"code": ["backend"]}, generated_root=generated)
    (generated / "backend").mkdir(parents=True)
    (generated / "backend" / "App.java").write_text("class App {}", encoding="utf-8")
    with pytest.raises(ProjectSetupLocked):
        save_output_layout(project, {"code": ["backend"], "doc": ["specs"]}, generated_root=generated)
    # saving the same layout is still allowed (no change)
    assert save_output_layout(project, {"code": ["backend"]}, generated_root=generated)["changed"] is False
    assert get_output_layout(project) == {"code": ["backend"], "doc": []}
