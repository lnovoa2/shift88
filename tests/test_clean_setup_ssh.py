from __future__ import annotations

import json
import sys
from pathlib import Path

import clean_project
import pytest
from project_setup import get_project_setup, get_source_repo, save_source_repo


@pytest.mark.parametrize("mode", ("--generated-only", "--output-only", "--full"))
def test_clean_resets_setup_ssh_for_every_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    project_config = tmp_path / "project.config.json"
    project_config.write_text(json.dumps({
        "project": {"name": "Example", "slug": "example"},
        "target_stack": {"active": "java_angular"},
    }), encoding="utf-8")
    runtime = tmp_path / "orchestration/runtime.config.yaml"
    runtime.parent.mkdir()
    runtime.write_text("output:\n  git:\n    repository: git@host:org/target.git\n", encoding="utf-8")
    save_source_repo(tmp_path, "git@host:org/source.git", "develop")
    generated = tmp_path / "output/generated/backend/App.java"
    generated.parent.mkdir(parents=True)
    generated.write_text("class App {}", encoding="utf-8")

    monkeypatch.setattr(clean_project, "ROOT", tmp_path)
    monkeypatch.setattr(clean_project, "WORKSPACE", tmp_path)
    monkeypatch.setattr(clean_project, "_PATHS", None)
    monkeypatch.delenv("SEM_RUNTIME_CONFIG", raising=False)

    monkeypatch.setattr(sys, "argv", ["clean_project.py", mode, "--dry-run"])
    assert clean_project.main() == 0
    assert get_source_repo(tmp_path)["repository"] == "git@host:org/source.git"
    assert get_project_setup(tmp_path)["repository"] == "git@host:org/target.git"
    assert generated.is_file()

    monkeypatch.setattr(sys, "argv", ["clean_project.py", mode])
    assert clean_project.main() == 0
    assert get_source_repo(tmp_path) == {"repository": "", "branch": ""}
    assert get_project_setup(tmp_path)["repository"] == ""
    assert json.loads(project_config.read_text(encoding="utf-8"))["target_stack"] == {"active": "java_angular"}
    assert not generated.exists()
