"""Tests for scripts/config_store.py (SQLite store for UI-persisted configuration)."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

import config_store as cs
import pytest

RUNTIME_YAML = """\
product: sem
output:
  git:
    repository: git@h:o/legacy.git
  s3:
    bucket: legacy-bucket  # obsolete key, must be ignored
logging:
  tool_logs_path: logs
"""


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("SHIFT88_DB", "SEM_RUNTIME_CONFIG", "SEM_LLM_SETTINGS_DIR"):
        monkeypatch.delenv(var, raising=False)
    cs._IMPORTED.clear()
    (tmp_path / "orchestration").mkdir()
    (tmp_path / "orchestration" / "runtime.config.yaml").write_text(RUNTIME_YAML, encoding="utf-8")
    (tmp_path / "project.config.json").write_text(json.dumps({
        "project": {"name": "legacy", "slug": "legacy", "package_base": "com.x"},
        "target_stack": {"active": "java_angular"},
    }), encoding="utf-8")
    yield tmp_path
    cs._IMPORTED.clear()


def test_reads_never_create_db(root: Path) -> None:
    cfg = cs.load_project_config(root)
    assert cfg["project"]["name"] == "legacy"
    cs.apply_runtime_overlay(root, {"output": {}})
    assert cs.get_setting(root, cs.NS_PROJECT, "project.name") is None
    assert not cs.db_path(root).exists()


def test_import_once_and_db_wins(root: Path) -> None:
    cs.save_project_config(root, {"project": {"name": "legacy", "slug": "legacy"}})
    assert cs.db_path(root).is_file()
    (root / "project.config.json").write_text(json.dumps({"project": {"name": "hand-edit"}}), encoding="utf-8")
    cs._IMPORTED.clear()
    cfg = cs.load_project_config(root)
    assert cfg["project"]["name"] == "legacy"
    assert cs.get_setting(root, cs.NS_RUNTIME, "output.git.repository") == "git@h:o/legacy.git"


def test_runtime_overlay(root: Path) -> None:
    cs.save_runtime_values(root, {"output.git.repository": "git@h:o/new.git"})
    raw = cs.apply_runtime_overlay(root, {"output": {"git": {"repository": "old", "push": True}}, "x": 1})
    assert raw["output"]["git"] == {"repository": "git@h:o/new.git", "push": True}
    assert raw["x"] == 1


def test_secrets_stay_in_db_and_legacy_file_removed(root: Path) -> None:
    llm_dir = root / "output" / "config" / "llm"
    llm_dir.mkdir(parents=True)
    legacy = llm_dir / "providers.json"
    legacy.write_text(json.dumps({"providers": {"a": {"api_key": "sk-secret"}}}), encoding="utf-8")
    cs.ensure_imported(root)
    assert not legacy.exists()
    assert cs.get_setting(root, cs.NS_LLM, cs.LLM_SETTINGS_KEY)["providers"]["a"]["api_key"] == "sk-secret"
    cs.set_settings(root, cs.NS_LLM, {cs.LLM_SETTINGS_KEY: {"k": "sk-2"}}, secret=True)
    with sqlite3.connect(cs.db_path(root)) as conn:
        hist = [r[0] for r in conn.execute("SELECT value FROM settings_history WHERE ns='llm'")]
    assert hist and all(v == "<secret>" for v in hist)
    assert "sk-secret" not in json.dumps(cs.load_project_config(root))


def test_history_limited(root: Path) -> None:
    for i in range(cs.HISTORY_LIMIT + 10):
        cs.set_settings(root, cs.NS_PROJECT, {"project.name": f"n{i}"})
    with sqlite3.connect(cs.db_path(root)) as conn:
        count = conn.execute("SELECT COUNT(*) FROM settings_history WHERE path='project.name'").fetchone()[0]
    assert count == cs.HISTORY_LIMIT
    assert cs.history(root, cs.NS_PROJECT, "project.name", 1)[0]["value"] == json.dumps(f"n{cs.HISTORY_LIMIT + 9}")


def test_concurrent_writes(root: Path) -> None:
    errors: list = []

    def work(n: int) -> None:
        try:
            for j in range(5):
                cs.set_settings(root, cs.NS_PROJECT, {"project.name": f"t{n}-{j}", "frontend.style": f"s{n}"})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert str(cs.get_setting(root, cs.NS_PROJECT, "project.name")).startswith("t")


def test_env_override(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = root / "custom" / "x.db"
    monkeypatch.setenv("SHIFT88_DB", str(custom))
    cs.set_settings(root, cs.NS_PROJECT, {"project.name": "env"})
    assert custom.is_file() and not (root / "output" / "config" / "shift88.db").exists()
    monkeypatch.setenv("SHIFT88_DB", "rel.db")
    assert cs.db_path(root) == root / "rel.db"
