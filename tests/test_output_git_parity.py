"""Output Git publication parity: shared core used by the launcher AND the headless
engine behind the dashboard / CLI (mg.py HeadlessMigrator / MigrationCore).

A local bare repository acts as the remote, so no SSH access is required.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from output_git import (
    OutputGitManager,
    PublishOutcome,
    build_output_git_manager,
    cleanup_output_git,
    commit_message,
    output_git_repo_root,
    output_git_state_path,
    prepare_output_git,
    publish_unit,
    retry_pending,
)
from runtime_launcher_config import OutputGitConfig


def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


requires_git = pytest.mark.skipif(not _git_available(), reason="git not available")

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}


def _paths(tmp_path: Path) -> SimpleNamespace:
    output = tmp_path / "output"
    generated = output / "generated"
    return SimpleNamespace(project_root=tmp_path, output_root=output, state_root=generated / ".migration-state",
                           generated_root=generated)


def _bare_remote(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], capture_output=True, check=True)
    return remote


def _remote_log(remote: Path, branch: str) -> list[str]:
    out = subprocess.run(["git", "--git-dir", str(remote), "log", "--format=%s", branch],
                         cwd=str(remote), capture_output=True, check=True)
    return out.stdout.decode("utf-8", errors="replace").splitlines()


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


# ── Pure helpers ────────────────────────────────────────────────────────────────

def test_commit_message_kinds() -> None:
    assert commit_message("migration", "Modelo") == "migration: Modelo"
    assert commit_message("refactor", "Modelo") == "refactor: Modelo"
    assert commit_message("todo", "Modelo") == "todo: resolver pendientes detectados en Modelo"


def test_build_manager_disabled_or_unconfigured(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    assert build_output_git_manager(OutputGitConfig(enabled=False, repository="git@h:o/r.git"),
                                    application_name="x", paths=paths) is None
    assert build_output_git_manager(OutputGitConfig(enabled=True, repository=""),
                                    application_name="x", paths=paths) is None
    assert publish_unit(None, tmp_path, "run", module="m", submodule="s") is None
    assert retry_pending(None, tmp_path, "run") is None


def test_build_manager_derives_branch_and_paths(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    mgr = build_output_git_manager(OutputGitConfig(enabled=True, repository="git@h:o/r.git"),
                                   application_name="Test Project", paths=paths)
    assert isinstance(mgr, OutputGitManager)
    assert mgr.branch == "feature/sem_test-project"
    assert mgr.repo_root == output_git_repo_root(paths) == tmp_path / "output"
    assert mgr.state_path == output_git_state_path(paths)
    explicit = build_output_git_manager(OutputGitConfig(enabled=True, repository="git@h:o/r.git", branch="mig/x"),
                                        application_name="ignored", paths=paths)
    assert explicit is not None and explicit.branch == "mig/x"


def test_container_ssh_preserves_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.setenv("SEM_IN_CONTAINER", "1")
    mgr = OutputGitManager(repository="git@h:o/r.git", branch="b", push=True, on_existing_branch="reuse",
                           repo_root=tmp_path)
    assert "-F /dev/null" not in mgr._env["GIT_SSH_COMMAND"]
    assert "BatchMode=yes" in mgr._env["GIT_SSH_COMMAND"]
    assert "ConnectTimeout=15" in mgr._env["GIT_SSH_COMMAND"]
    monkeypatch.delenv("SEM_IN_CONTAINER")
    mgr = OutputGitManager(repository="git@h:o/r.git", branch="b", push=True, on_existing_branch="reuse",
                           repo_root=tmp_path)
    assert "-F /dev/null" not in mgr._env["GIT_SSH_COMMAND"]


def test_log_line_variants() -> None:
    assert "failed" in PublishOutcome(message="migration: A", error="boom").log_line()
    from output_git import GitCommitResult
    ok = PublishOutcome(message="migration: A", result=GitCommitResult(True, True, "abcdef1234", "b"))
    assert ok.log_line() == "output git: migration: A -> abcdef12 (pushed)"
    skip = PublishOutcome(message="migration: A", result=GitCommitResult(False, False, "", "b", "no_changes"))
    assert "no changes" in skip.log_line()


# ── Shared lifecycle against a local bare remote ───────────────────────────────

@requires_git
def test_publish_unit_commits_pushes_and_traces(tmp_path: Path) -> None:
    remote = _bare_remote(tmp_path)
    paths = _paths(tmp_path)
    mgr = build_output_git_manager(OutputGitConfig(enabled=True, repository=str(remote)),
                                   application_name="test-project", paths=paths, env=GIT_ENV)
    assert mgr is not None
    assert prepare_output_git(mgr) == "feature/sem_test-project"
    _write(paths.generated_root, "backend/App.java", "class App {}")
    outcome = publish_unit(mgr, tmp_path, "run-1", module="02-Mod", submodule="03-Sub")
    assert outcome is not None and outcome.error == ""
    assert outcome.result is not None and outcome.result.committed and outcome.result.pushed
    assert _remote_log(remote, mgr.branch)[0] == "migration: 03-Sub"
    events = tmp_path / "output" / "logs" / "runs" / "run-1" / "events.jsonl"
    rows = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("event") == "output_git_commit" and r.get("pushed") for r in rows)
    # Same code again but the trace changed the output tree (logs live inside
    # output/) → a new commit captures the log delta, never an empty one.
    again = publish_unit(mgr, tmp_path, "run-1", module="02-Mod", submodule="03-Sub")
    assert again is not None and again.result is not None and again.result.committed
    assert _remote_log(remote, mgr.branch)[0] == "migration: 03-Sub"


@requires_git
def test_cleanup_detaches_repo_and_keeps_content(tmp_path: Path) -> None:
    remote = _bare_remote(tmp_path)
    paths = _paths(tmp_path)
    mgr = build_output_git_manager(OutputGitConfig(enabled=True, repository=str(remote)),
                                   application_name="app", paths=paths, env=GIT_ENV)
    assert mgr is not None
    prepare_output_git(mgr)
    _write(paths.generated_root, "backend/App.java", "class App {}")
    assert mgr.commit("migration: First").pushed
    output_git_state_path(paths).parent.mkdir(parents=True, exist_ok=True)
    output_git_state_path(paths).write_text('{"pending_push": true}', encoding="utf-8")

    assert cleanup_output_git(paths) is True
    # Detached: git metadata and marker gone, generated content untouched.
    assert not (paths.output_root / ".git").exists()
    assert not output_git_state_path(paths).exists()
    assert (paths.generated_root / "backend" / "App.java").exists()
    assert cleanup_output_git(paths) is False


# ── Headless engine (dashboard / CLI) uses the same lifecycle ───────────────────

def _headless_project(tmp_path: Path, repository: str, *, enabled: bool = True) -> Path:
    runtime = tmp_path / "runtime.yaml"
    runtime.write_text(yaml.safe_dump({
        "paths": {"documentation": str(tmp_path / "input" / "documentation"),
                  "output_root": str(tmp_path / "output")},
        "launcher": {"environment": GIT_ENV},
        "output": {"git": {"enabled": enabled, "repository": repository, "branch": "", "push": True}},
    }, sort_keys=False), encoding="utf-8")
    (tmp_path / "project.config.json").write_text(
        json.dumps({"project": {"name": "Test App", "slug": "test-project"}}), encoding="utf-8")
    return runtime


@requires_git
def test_headless_prepare_and_publish_like_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mg import HeadlessMigrator

    remote = _bare_remote(tmp_path)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(_headless_project(tmp_path, str(remote))))
    migrator = HeadlessMigrator(tmp_path)
    migrator.run_id = "run-h"
    assert migrator._prepare_output_git() is True
    assert migrator._output_git is not None and migrator._output_git.branch == "feature/sem_test-project"
    _write(migrator.paths.generated_root, "frontend/src/App.tsx", "export default 1")
    migrator._publish_output_git("02-Mod", "03-Punto de Entrada")
    assert _remote_log(remote, "feature/sem_test-project")[0] == "migration: 03-Punto de Entrada"
    first = migrator._output_git
    assert migrator._prepare_output_git() is True and migrator._output_git is first  # reused in loops


def test_headless_prepare_disabled_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mg import HeadlessMigrator

    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(_headless_project(tmp_path, "git@h:o/r.git", enabled=False)))
    migrator = HeadlessMigrator(tmp_path)
    assert migrator._prepare_output_git() is True and migrator._output_git is None
    migrator._publish_output_git("m", "s")  # no manager → nothing happens


def test_headless_prepare_unreachable_repo_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mg import HeadlessMigrator

    missing = tmp_path / "does-not-exist.git"
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(_headless_project(tmp_path, str(missing))))
    migrator = HeadlessMigrator(tmp_path)
    logs: list[str] = []
    monkeypatch.setattr(migrator, "_log", logs.append)
    monkeypatch.setattr(migrator, "_append_event", lambda *a, **k: None)
    assert migrator._prepare_output_git() is False
    assert any("preflight failed" in line for line in logs)


def test_headless_start_publishes_after_success_and_skips_on_failure(tmp_path: Path, monkeypatch) -> None:
    """start(): prepare before running agents, publish only when rc == 0."""
    import headless_engine
    import mg

    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(_headless_project(tmp_path, "git@h:o/r.git", enabled=False)))
    migrator = mg.HeadlessMigrator(tmp_path)
    module = mg.ModuleRef(title="Mod", code="M", directory="02-Mod")
    submodule = mg.SubmoduleRef(title="Sub", stem="03-Sub")
    monkeypatch.setattr(migrator, "_resolve_start_target", lambda *_a: (module, submodule))
    monkeypatch.setattr(migrator, "_ai_runtime_configuration_errors", lambda: [])
    monkeypatch.setattr(migrator, "_enforce_input_coherence", lambda: None)
    monkeypatch.setattr(headless_engine, "WorkspaceValidator", lambda _p: SimpleNamespace(validate=lambda: SimpleNamespace(ok=True)))
    for name in ("_acquire_lock", "_release_lock", "_write_stack_marker", "_write_status", "_write_status_patch",
                 "_write_summary", "_append_event"):
        monkeypatch.setattr(migrator, name, lambda *a, **k: None)
    monkeypatch.setattr(migrator, "_module_key", lambda _m: "02-Mod")
    monkeypatch.setattr(migrator, "_artifact_paths", lambda *_a: {})
    monkeypatch.setattr(headless_engine, "run_logrotate", lambda: None)
    calls: list[str] = []
    monkeypatch.setattr(migrator, "_prepare_output_git", lambda: calls.append("prepare") or True)
    monkeypatch.setattr(migrator, "_publish_output_git", lambda m, s: calls.append(f"publish:{m}/{s}"))

    monkeypatch.setattr(migrator, "_run_submodule", lambda *_a: calls.append("run") or 0)
    assert migrator.start() == 0
    assert calls == ["prepare", "run", "publish:02-Mod/03-Sub"]

    calls.clear()
    monkeypatch.setattr(migrator, "_run_submodule", lambda *_a: calls.append("run") or 1)
    assert migrator.start() == 1
    assert calls == ["prepare", "run"]

    calls.clear()
    monkeypatch.setattr(migrator, "_prepare_output_git", lambda: calls.append("prepare") and False)
    assert migrator.start() == 2
    assert calls == ["prepare"]  # agents never run when the destination repo is unusable
