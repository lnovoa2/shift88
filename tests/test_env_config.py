from __future__ import annotations

import os
from pathlib import Path

import yaml
from env_config import load_project_env, parse_env_file, read_project_env


def test_env_precedence_exported_local_base(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / ".env").write_text("SEM_TEST_VALUE=base\nSEM_BASE_ONLY=base\n", encoding="utf-8")
    (tmp_path / ".env.local").write_text("SEM_TEST_VALUE=local\n", encoding="utf-8")
    monkeypatch.delenv("SEM_TEST_VALUE", raising=False)
    monkeypatch.delenv("SEM_BASE_ONLY", raising=False)
    assert read_project_env(tmp_path) == {"SEM_TEST_VALUE": "local", "SEM_BASE_ONLY": "base"}
    load_project_env(tmp_path)
    assert os.environ["SEM_TEST_VALUE"] == "local"
    assert os.environ["SEM_BASE_ONLY"] == "base"
    monkeypatch.setenv("SEM_TEST_VALUE", "exported")
    load_project_env(tmp_path)
    assert os.environ["SEM_TEST_VALUE"] == "exported"
    load_project_env(tmp_path, override=True)
    assert os.environ["SEM_TEST_VALUE"] == "local"


def test_env_parser_quotes_export_comments_and_no_interpolation(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "export MODEL='model with spaces'\n"
        'TOKEN="literal${HOME}" # ignored comment\n'
        "EMPTY=\n# comment\n",
        encoding="utf-8",
    )
    assert parse_env_file(env) == {"MODEL": "model with spaces", "TOKEN": "literal${HOME}", "EMPTY": ""}


def test_compose_env_files_give_local_precedence() -> None:
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "deployment/docker-compose.yml").read_text(encoding="utf-8"))
    assert [item["path"] for item in compose["services"]["mg"]["env_file"]] == [
        "../.env", "../.env.local",
    ]
