from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml
from clean_project import run_clean


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("MG_WORKSPACE", "SEM_WORKSPACE_ROOT", "SEM_RUNTIME_CONFIG", "SEM_IN_CONTAINER",
                "SEM_GENERATED_CODE_ROOT", "SEM_LEGACY_GRAPH_ROOT", "SEM_TARGET_GRAPH_ROOT"):
        monkeypatch.delenv(key, raising=False)
    runtime = tmp_path / "orchestration/runtime.config.yaml"
    runtime.parent.mkdir()
    runtime.write_text("paths: {}\n", encoding="utf-8")
    (tmp_path / "project.config.json").write_text('{"project":{"name":"Example"}}', encoding="utf-8")
    for rel in ("input/code/Legacy.java", "output/generated/backend/App.java",
                "pre-migration/codegraph/legacy/index", "pre-migration/codegraph/target/index",
                "pre-migration/legacy-doc-prep/template.md", "pre-migration/documentation-index/model.json"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("evidence", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("mode", ["generated-only", "output-only", "full"])
def test_clean_preview_and_execution_preserve_inputs_and_graphs(workspace: Path, mode: str) -> None:
    assert run_clean(workspace, mode, dry_run=True) == 0
    assert (workspace / "output/generated/backend/App.java").is_file()
    assert (workspace / "pre-migration/documentation-index/model.json").is_file()
    assert run_clean(workspace, mode) == 0
    assert not (workspace / "output/generated/backend/App.java").exists()
    assert (workspace / "output/generated").is_dir()
    assert not (workspace / "pre-migration/documentation-index").exists()
    for rel in ("input/code/Legacy.java", "pre-migration/codegraph/legacy/index",
                "pre-migration/codegraph/target/index", "pre-migration/legacy-doc-prep/template.md"):
        assert (workspace / rel).read_text(encoding="utf-8") == "evidence"
    assert not (workspace / "pre-migration/.sem-clean.lock").exists()


@pytest.mark.parametrize("mode", ["generated-only", "output-only", "full"])
def test_clean_preserves_bind_source_alias(workspace: Path, monkeypatch, mode: str) -> None:
    import clean_project

    generated = workspace / "output/generated"
    alias = workspace / "custom-generated"
    alias.mkdir()
    monkeypatch.setenv("SEM_GENERATED_CODE_ROOT", str(alias))
    original_lstat = clean_project._lstat
    source_stat = generated.stat()
    monkeypatch.setattr(
        clean_project, "_lstat", lambda path: source_stat if path == alias else original_lstat(path),
    )
    monkeypatch.setattr(clean_project.os.path, "ismount", lambda path: False)
    assert run_clean(workspace, mode) == 0
    assert generated.is_dir()
    assert not (generated / "backend").exists()
    assert alias.is_dir()


@pytest.mark.parametrize("relative", ["output", "output/aliased-input"])
def test_clean_refuses_input_evidence_alias(workspace: Path, monkeypatch, capsys, relative: str) -> None:
    import clean_project

    protected = workspace / relative
    protected.mkdir(exist_ok=True)
    sentinel = protected / "Legacy.java"
    sentinel.write_text("evidence", encoding="utf-8")
    original_lstat = clean_project._lstat
    protected_stat = protected.stat()
    monkeypatch.setattr(
        clean_project, "_lstat",
        lambda path: protected_stat if path == workspace / "input" else original_lstat(path),
    )
    assert run_clean(workspace) == 1
    assert "input or CodeGraph evidence" in capsys.readouterr().err
    assert sentinel.read_text(encoding="utf-8") == "evidence"


@pytest.mark.parametrize("status", ["starting", "running", "stopping"])
def test_clean_refuses_active_run(workspace: Path, status: str, capsys) -> None:
    current = workspace / "output/generated/.migration-state/current.json"
    current.parent.mkdir()
    current.write_text(json.dumps({"status": status}), encoding="utf-8")
    assert run_clean(workspace) == 1
    assert "migration is active" in capsys.readouterr().err
    assert (workspace / "output/generated/backend/App.java").is_file()
    assert not (workspace / "pre-migration/.sem-clean.lock").exists()


def test_clean_refuses_run_lock_and_concurrent_cleanup(workspace: Path) -> None:
    lock = workspace / "output/generated/.migration-state/locks/workspace.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("{}", encoding="utf-8")
    assert run_clean(workspace) == 1
    lock.unlink()
    clean_lock = workspace / "pre-migration/.sem-clean.lock"
    clean_lock.write_text("another cleanup", encoding="utf-8")
    assert run_clean(workspace) == 1
    assert clean_lock.read_text(encoding="utf-8") == "another cleanup"
    assert (workspace / "output/generated/backend/App.java").is_file()


@pytest.mark.parametrize("purpose", ["migration", "clean"])
def test_clean_observes_shared_workspace_lock(workspace: Path, purpose: str) -> None:
    from workspace_lock import acquire_workspace_lock

    with acquire_workspace_lock(workspace / "pre-migration", purpose) as lock:
        assert run_clean(workspace) == 1
        assert run_clean(workspace, dry_run=True) == 1
        assert lock.is_held()
        assert (workspace / "output/generated/backend/App.java").is_file()
    assert run_clean(workspace, dry_run=True) == 0


@pytest.mark.parametrize("payload", ["{}", "not json", ""])
def test_clean_fails_closed_with_corrupt_lock(workspace: Path, payload: str) -> None:
    lock = workspace / "pre-migration/.sem-workspace.lock"
    lock.write_text(payload, encoding="utf-8")
    assert run_clean(workspace, dry_run=True) == 1
    assert run_clean(workspace) == 1
    assert lock.read_text(encoding="utf-8") == payload
    assert (workspace / "output/generated/backend/App.java").is_file()


def test_clean_uses_external_runtime_and_custom_state(workspace: Path, monkeypatch) -> None:
    runtime = workspace / "custom.yaml"
    runtime.write_text(yaml.safe_dump({"paths": {
        "output_root": str(workspace / "custom-output"),
        "state_root": str(workspace / "custom-state"),
    }}), encoding="utf-8")
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    state = workspace / "custom-state"
    state.mkdir()
    (state / "current.json").write_text('{"status":"running"}', encoding="utf-8")
    assert run_clean(workspace) == 1
    (state / "current.json").write_text('{"status":"completed"}', encoding="utf-8")
    output = workspace / "custom-output/App.java"
    output.parent.mkdir()
    output.write_text("class App {}", encoding="utf-8")
    assert run_clean(workspace) == 0
    assert not output.exists()
    assert not (state / "current.json").exists()
    assert (workspace / "output/generated/backend/App.java").is_file()


def test_clean_rejects_workspace_root_as_output(workspace: Path, monkeypatch) -> None:
    runtime = workspace / "unsafe.yaml"
    runtime.write_text(yaml.safe_dump({"paths": {"output_root": str(workspace)}}), encoding="utf-8")
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    assert run_clean(workspace) == 1
    assert (workspace / "input/code/Legacy.java").is_file()


def test_clean_rejects_output_inside_input(workspace: Path, monkeypatch) -> None:
    monkeypatch.setenv("SEM_GENERATED_CODE_ROOT", str(workspace / "input/code"))
    assert run_clean(workspace) == 1
    assert (workspace / "input/code/Legacy.java").read_text(encoding="utf-8") == "evidence"
    assert (workspace / "output/generated/backend/App.java").is_file()


def test_clean_handles_independent_generated_root(workspace: Path, monkeypatch) -> None:
    generated = workspace / "separate-generated"
    generated.mkdir()
    (generated / "App.java").write_text("class App {}", encoding="utf-8")
    monkeypatch.setenv("SEM_GENERATED_CODE_ROOT", str(generated))
    assert run_clean(workspace, dry_run=True) == 0
    assert (generated / "App.java").is_file()
    assert run_clean(workspace) == 0
    assert not (generated / "App.java").exists()
    assert (workspace / "input/code/Legacy.java").is_file()


def test_clean_preserves_nested_bind_mount_directory(workspace: Path, monkeypatch) -> None:
    generated = workspace / "output/generated"
    monkeypatch.setattr("clean_project.os.path.ismount", lambda path: Path(path) == generated)
    assert run_clean(workspace) == 0
    assert generated.is_dir()
    assert not list(generated.iterdir())


def test_clean_preserves_token_usage(workspace: Path) -> None:
    usage = workspace / "output/generated/.migration-state/token-usage.json"
    usage.parent.mkdir()
    usage.write_text('{"tokens":10}', encoding="utf-8")
    assert run_clean(workspace, keep_token_usage=True) == 0
    assert json.loads(usage.read_text(encoding="utf-8")) == {"tokens": 10}
    assert not (workspace / "output/generated/backend/App.java").exists()


def test_clean_rejects_invalid_options_before_deleting(workspace: Path) -> None:
    assert run_clean(workspace, "invalid") == 2
    assert run_clean(workspace, "output-only", keep_token_usage=True) == 2
    assert (workspace / "output/generated/backend/App.java").is_file()


@pytest.mark.parametrize("mode", ["generated-only", "output-only", "full"])
def test_clean_dry_run_leaves_workspace_byte_for_byte_unchanged(workspace: Path, mode: str) -> None:
    def snapshot() -> dict:
        return {
            str(path.relative_to(workspace)): (
                path.stat().st_mode, path.stat().st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None,
            )
            for path in workspace.rglob("*")
        }

    before = snapshot()
    assert run_clean(workspace, mode, dry_run=True) == 0
    assert snapshot() == before


def test_clean_failure_keeps_setup_configuration(workspace: Path, monkeypatch) -> None:
    import clean_project
    from project_setup import save_source_repo

    save_source_repo(workspace, "git@host:org/legacy.git", "main")
    old_config = (workspace / "project.config.json").read_bytes()

    def cannot_remove(path: Path, warnings: list[str]) -> None:
        warnings.append(f"permission denied: {path}")

    monkeypatch.setattr(clean_project, "_remove_child", cannot_remove)
    assert run_clean(workspace) == 1
    assert (workspace / "project.config.json").read_bytes() == old_config
    assert (workspace / "output/generated/backend/App.java").exists()


@pytest.mark.parametrize("mode", ["generated-only", "output-only", "full"])
def test_clean_keeps_history_config_and_run_logs(workspace: Path, mode: str) -> None:
    kept = {
        "output/logs/history/20260101-000000/traceability.json": "{}",
        "output/logs/runs/run-1/live.log": "log",
        "output/config/shift88.db": "db",
    }
    wiped = [
        "output/generated/backend/App.java",
        "output/run-status/run-1/terminal-summary.json",
        "output/logs/modules/m/s/submodule.log",
        "output/generated/.migration-state/current.json",
    ]
    for rel, text in kept.items():
        (workspace / rel).parent.mkdir(parents=True, exist_ok=True)
        (workspace / rel).write_text(text, encoding="utf-8")
    for rel in wiped:
        (workspace / rel).parent.mkdir(parents=True, exist_ok=True)
        (workspace / rel).write_text('{"status": "failed"}', encoding="utf-8")
    assert run_clean(workspace, mode) == 0
    for rel, text in kept.items():
        assert (workspace / rel).read_text(encoding="utf-8") == text
    for rel in wiped:
        assert not (workspace / rel).exists()
