from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import headless_engine
import pytest
import yaml
from headless_engine import HeadlessMigrator, MgError, ModuleRef, SubmoduleRef
from migration_core import MigrationCore, MigrationEvent
from workspace_lock import (
    WorkspaceLockBusy,
    WorkspaceLockCorrupt,
    WorkspaceLockError,
    acquire_workspace_lock,
    read_workspace_lock,
    recover_abandoned_workspace_lock,
    workspace_lock_path,
)

MODULE = ModuleRef("Test Module", code="TEST", directory="02-Test Module")
SUBMODULE = SubmoduleRef("First Flow", "First Flow")


@pytest.fixture
def migrator_factory(tmp_path: Path, monkeypatch):
    runtime = tmp_path / "runtime.yaml"
    runtime.write_text(yaml.safe_dump({
        "paths": {
            "documentation": str(tmp_path / "input" / "documentation"),
            "output_root": str(tmp_path / "output"),
            "state_root": str(tmp_path / "state"),
        },
        "launcher": {"workflow_agents": {"prepare": "analyst", "implement": ["backend"], "qa": "validator", "fix": "fix"}},
    }), encoding="utf-8")
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    # Agent commands need a configured provider.
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "github_pat_" + "T" * 30)
    import llm_settings
    monkeypatch.setattr(llm_settings, "runner_env", lambda *_a, **_k: {"MIGRATION_LLM_PROVIDER": "copilot"})
    return lambda cls=HeadlessMigrator: cls(tmp_path)


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_lock_lives_in_pre_migration_root(migrator_factory) -> None:
    migrator = migrator_factory()
    assert migrator.lock_path == migrator.paths.pre_migration_root / ".sem-workspace.lock"


def test_second_engine_cannot_acquire_even_when_state_is_terminal(migrator_factory) -> None:
    first, second = migrator_factory(), migrator_factory()
    first._acquire_lock(MODULE, SUBMODULE, "run-a")
    second.current_state_path.parent.mkdir(parents=True, exist_ok=True)
    second.current_state_path.write_text(json.dumps({"status": "passed"}), encoding="utf-8")

    with pytest.raises(MgError, match="Workspace is locked"):
        second._acquire_lock(MODULE, SUBMODULE, "run-b")

    assert read_workspace_lock(first.paths.pre_migration_root)["run_id"] == "run-a"
    first._release_lock()
    assert not first.lock_path.exists()


def test_concurrent_acquire_has_exactly_one_winner(tmp_path: Path) -> None:
    results: list[str] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        try:
            acquire_workspace_lock(tmp_path, "migration")
            results.append("ok")
        except WorkspaceLockBusy:
            results.append("busy")

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("ok") == 1


def test_clean_and_migration_share_the_same_lock(migrator_factory) -> None:
    migrator = migrator_factory()
    with acquire_workspace_lock(migrator.paths.pre_migration_root, "clean"):
        with pytest.raises(MgError, match="purpose=clean"):
            migrator._acquire_lock(MODULE, SUBMODULE, "run-a")
    assert not migrator.lock_path.exists()
    migrator._acquire_lock(MODULE, SUBMODULE, "run-a")
    with pytest.raises(WorkspaceLockBusy):
        acquire_workspace_lock(migrator.paths.pre_migration_root, "clean")
    migrator._release_lock()


def test_release_never_removes_a_replacement_lock(migrator_factory, capsys) -> None:
    migrator = migrator_factory()
    migrator._acquire_lock(MODULE, SUBMODULE, "run-a")
    replacement = {"purpose": "migration", "token": "other-token", "run_id": "run-b"}
    migrator.lock_path.write_text(json.dumps(replacement), encoding="utf-8")

    migrator._release_lock()

    assert json.loads(migrator.lock_path.read_text(encoding="utf-8"))["token"] == "other-token"
    assert "no longer owned" in capsys.readouterr().out


def test_unexpected_start_failure_marks_run_failed_and_releases_lock(migrator_factory, monkeypatch) -> None:
    migrator = migrator_factory()
    monkeypatch.setattr(migrator, "_resolve_start_target", lambda *_a: (MODULE, SUBMODULE))
    monkeypatch.setattr(migrator, "_ai_runtime_configuration_errors", lambda: [])
    monkeypatch.setattr(migrator, "_enforce_input_coherence", lambda: None)
    monkeypatch.setattr(headless_engine, "WorkspaceValidator",
                        lambda _p: SimpleNamespace(validate=lambda: SimpleNamespace(ok=True)))
    monkeypatch.setattr(migrator, "_write_stack_marker", lambda: None)
    monkeypatch.setattr(migrator, "_codegraph_reset_if_clean_slate", lambda: None)
    monkeypatch.setattr(migrator, "_prepare_stack_environment", lambda: True)
    monkeypatch.setattr(migrator, "_prepare_output_git", lambda: True)

    def boom(*_a):
        raise RuntimeError("agent exploded")

    monkeypatch.setattr(migrator, "_run_submodule", boom)

    with pytest.raises(RuntimeError, match="agent exploded"):
        migrator.start()

    state = json.loads(migrator.current_state_path.read_text(encoding="utf-8"))
    assert state["status"] == "failed"
    assert state["exit_code"] == 1
    assert state["finished_at"]
    assert any("agent exploded" in error for error in state["errors"])
    assert not migrator.lock_path.exists()
    events = (migrator.paths.run_log_dir(migrator.run_id) / "events.jsonl").read_text(encoding="utf-8")
    assert "migration_failed" in events


def test_unexpected_failure_survives_summary_errors(migrator_factory, monkeypatch, capsys) -> None:
    migrator = migrator_factory()
    migrator.run_id = "run-x"

    def broken_summary(_rc):
        raise OSError("disk full")

    monkeypatch.setattr(migrator, "_write_summary", broken_summary)
    migrator._record_unexpected_failure(MODULE, SUBMODULE, RuntimeError("boom"))

    assert json.loads(migrator.current_state_path.read_text(encoding="utf-8"))["status"] == "failed"
    assert "could not write summary" in capsys.readouterr().out


@pytest.mark.parametrize("child_rc", [-15, 0])
def test_start_normalizes_requested_stop_to_130(migrator_factory, monkeypatch, child_rc) -> None:
    migrator = migrator_factory()
    monkeypatch.setattr(migrator, "_resolve_start_target", lambda *_a: (MODULE, SUBMODULE))
    monkeypatch.setattr(migrator, "_ai_runtime_configuration_errors", lambda: [])
    monkeypatch.setattr(migrator, "_enforce_input_coherence", lambda: None)
    monkeypatch.setattr(headless_engine, "WorkspaceValidator",
                        lambda _p: SimpleNamespace(validate=lambda: SimpleNamespace(ok=True)))
    for name in ("_write_stack_marker", "_codegraph_reset_if_clean_slate"):
        monkeypatch.setattr(migrator, name, lambda: None)
    for name in ("_prepare_stack_environment", "_prepare_output_git"):
        monkeypatch.setattr(migrator, name, lambda: True)
    monkeypatch.setattr(headless_engine, "run_logrotate", lambda: None)

    def stopped(*_a):
        migrator._write_status_patch({"stop_requested": True, "phase": "probe sleep"})
        return child_rc

    monkeypatch.setattr(migrator, "_run_submodule", stopped)
    assert migrator.start() == 130
    state = migrator._read_json(migrator.current_state_path)
    assert state["status"] == state["phase"] == "stopped"
    assert state["exit_code"] == 130
    assert state["terminal_phase"] == "probe sleep"
    assert not migrator.lock_path.exists()
    events = [json.loads(line) for line in
              (migrator.paths.run_log_dir(migrator.run_id) / "events.jsonl").read_text().splitlines()]
    assert next(event for event in events if event["event"] == "migration_stopped")["rc"] == 130
    assert not any(event["event"] == "migration_completed" for event in events)


def test_terminated_subprocess_normalizes_requested_stop_to_130(migrator_factory) -> None:
    migrator = migrator_factory()
    migrator._write_status({"stop_requested": True})
    rc = migrator._run_command(
        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"],
        "probe sleep", "", "", "",
    )
    assert rc == 130


def test_recover_requires_matching_token(tmp_path: Path) -> None:
    lock = acquire_workspace_lock(tmp_path, "migration")
    with pytest.raises(WorkspaceLockError, match="token mismatch"):
        recover_abandoned_workspace_lock(tmp_path, "wrong", force=True)
    assert lock.is_held()
    lock.release()


def test_recover_refuses_live_owner(tmp_path: Path) -> None:
    lock = acquire_workspace_lock(tmp_path, "migration")
    with pytest.raises(WorkspaceLockError, match="still running"):
        recover_abandoned_workspace_lock(tmp_path, lock.token)
    assert lock.is_held()
    lock.release()


def test_recover_refuses_live_same_host_owner_even_with_force(tmp_path: Path) -> None:
    lock = acquire_workspace_lock(tmp_path, "migration")
    with pytest.raises(WorkspaceLockError, match="still running"):
        recover_abandoned_workspace_lock(tmp_path, lock.token, force=True)
    assert lock.is_held()
    lock.release()


def test_recover_removes_dead_owner_on_same_host(tmp_path: Path) -> None:
    lock = acquire_workspace_lock(tmp_path, "migration")
    owner = dict(lock.owner, pid=_dead_pid(), pid_start_time="")
    workspace_lock_path(tmp_path).write_text(json.dumps(owner), encoding="utf-8")

    removed = recover_abandoned_workspace_lock(tmp_path, lock.token)

    assert removed["token"] == lock.token
    assert read_workspace_lock(tmp_path) is None


def test_recover_other_container_requires_explicit_force(tmp_path: Path) -> None:
    lock = acquire_workspace_lock(tmp_path, "migration")
    owner = dict(lock.owner, hostname="other-container", pid=_dead_pid())
    workspace_lock_path(tmp_path).write_text(json.dumps(owner), encoding="utf-8")

    with pytest.raises(WorkspaceLockError, match="Cannot prove"):
        recover_abandoned_workspace_lock(tmp_path, lock.token)
    assert read_workspace_lock(tmp_path)["token"] == lock.token

    recover_abandoned_workspace_lock(tmp_path, lock.token, force=True)
    assert read_workspace_lock(tmp_path) is None


def test_original_holder_release_after_recovery_does_not_remove_new_lock(tmp_path: Path) -> None:
    old = acquire_workspace_lock(tmp_path, "migration")
    workspace_lock_path(tmp_path).write_text(json.dumps(dict(old.owner, hostname="gone-container")), encoding="utf-8")
    recover_abandoned_workspace_lock(tmp_path, old.token, force=True)
    new = acquire_workspace_lock(tmp_path, "clean")

    assert old.release() is False
    assert new.is_held()
    assert new.release() is True


def test_request_stop_reports_termination_failure(migrator_factory, monkeypatch) -> None:
    core = migrator_factory(MigrationCore)
    core.current_process = SimpleNamespace(pid=4242)

    def fail(_proc):
        raise OSError("permission denied")

    monkeypatch.setattr("migration_core.terminate_process_tree", fail)
    with pytest.raises(MgError, match="could not terminate agent process 4242"):
        core.request_stop()
    assert core._stop_event.is_set()
    assert json.loads(core.current_state_path.read_text(encoding="utf-8"))["stop_requested"] is True


def test_request_stop_reports_state_write_failure(migrator_factory, monkeypatch) -> None:
    core = migrator_factory(MigrationCore)

    def fail(_patch):
        raise PermissionError("read-only state")

    monkeypatch.setattr(core, "_write_status_patch", fail)
    with pytest.raises(MgError, match="could not persist stop request"):
        core.request_stop()


def test_request_stop_success(migrator_factory, monkeypatch) -> None:
    core = migrator_factory(MigrationCore)
    killed: list[object] = []
    core.current_process = SimpleNamespace(pid=1)
    monkeypatch.setattr("migration_core.terminate_process_tree", killed.append)
    core.request_stop()
    assert killed == [core.current_process]
    assert core._interrupted()


def test_failing_event_sink_is_logged_not_raised(migrator_factory, capsys) -> None:
    class Sink:
        def emit(self, event: MigrationEvent) -> None:
            raise RuntimeError("sink down")

        def should_stop(self) -> bool:
            raise RuntimeError("sink down")

    core = migrator_factory(MigrationCore)
    core.event_sink = Sink()
    core._log("hello\n")
    assert core._interrupted() is False
    out = capsys.readouterr().out
    assert "event sink emit failed" in out
    assert "should_stop failed" in out


@pytest.mark.parametrize("legacy", ["state/locks/workspace.lock", "pre-migration/.sem-clean.lock"])
def test_legacy_locks_block_without_removal(migrator_factory, legacy: str) -> None:
    migrator = migrator_factory()
    legacy_path = next(path for path in migrator.legacy_lock_paths if str(path).endswith(legacy))
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("{}", encoding="utf-8")

    with pytest.raises(MgError, match="older version"):
        migrator._acquire_lock(MODULE, SUBMODULE, "run-a")

    assert legacy_path.exists()
    assert not migrator.lock_path.exists()


def test_lock_is_held_before_workspace_validation(migrator_factory, monkeypatch) -> None:
    migrator = migrator_factory()
    monkeypatch.setattr(migrator, "_resolve_start_target", lambda *_a: (MODULE, SUBMODULE))
    monkeypatch.setattr(migrator, "_ai_runtime_configuration_errors", lambda: [])
    seen: list[bool] = []

    def validate():
        seen.append(migrator.lock_path.exists())
        return SimpleNamespace(ok=False, errors=["not writable"])

    monkeypatch.setattr(headless_engine, "WorkspaceValidator", lambda _p: SimpleNamespace(validate=validate))
    with pytest.raises(MgError, match="Workspace unavailable"):
        migrator.start()
    assert seen == [True]
    assert not migrator.lock_path.exists()
    assert not migrator.current_state_path.exists()


@pytest.mark.parametrize("content", ["", "not json", "[]", "{}", '{"token": ""}'])
def test_malformed_lock_fails_closed(tmp_path: Path, content: str) -> None:
    path = workspace_lock_path(tmp_path)
    path.write_text(content, encoding="utf-8")

    with pytest.raises(WorkspaceLockCorrupt):
        read_workspace_lock(tmp_path)
    with pytest.raises(WorkspaceLockBusy, match="Workspace is locked"):
        acquire_workspace_lock(tmp_path, "clean")
    with pytest.raises(WorkspaceLockError):
        recover_abandoned_workspace_lock(tmp_path, "any", force=True)
    assert path.read_text(encoding="utf-8") == content


def test_unwritable_lock_dir_raises_lock_error(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(WorkspaceLockError, match="Cannot create workspace lock"):
        acquire_workspace_lock(blocker, "migration")


def test_codegraph_sync_takes_shared_lock(migrator_factory, monkeypatch) -> None:
    migrator = migrator_factory()
    seen: list[str] = []
    monkeypatch.setattr(migrator, "_run_simple",
                        lambda *_a, **_k: seen.append(read_workspace_lock(migrator.paths.pre_migration_root)["purpose"]) or 0)
    assert migrator.codegraph_sync() == 0
    assert seen == ["codegraph-sync"]
    assert not migrator.lock_path.exists()

    with acquire_workspace_lock(migrator.paths.pre_migration_root, "clean"):
        with pytest.raises(MgError, match="purpose=clean"):
            migrator.codegraph_sync()
    assert seen == ["codegraph-sync"]


def test_codegraph_sync_inside_locked_run_does_not_relock(migrator_factory, monkeypatch) -> None:
    migrator = migrator_factory()
    monkeypatch.setattr(migrator, "_run_simple", lambda *_a, **_k: 0)
    migrator._acquire_lock(MODULE, SUBMODULE, "run-a")
    assert migrator.codegraph_sync() == 0
    assert read_workspace_lock(migrator.paths.pre_migration_root)["purpose"] == "migration"
    migrator._release_lock()


def test_rejected_task_pack_is_quarantined_not_left_as_accepted_scope(migrator_factory, monkeypatch, tmp_path) -> None:
    migrator = migrator_factory()
    document = migrator.docs_root / "Module/Submodule.md"
    document.parent.mkdir(parents=True)
    document.write_text("# Specification")
    pack = migrator._task_spec_dir("Module", "Submodule") / "submodule-task-pack.md"
    pack.parent.mkdir(parents=True)
    pack.write_text("# Pack")
    executable = tmp_path / "tool"
    executable.write_text(f"#!{sys.executable}\nprint('done')\n")
    executable.chmod(0o755)
    monkeypatch.setattr(migrator, "_agent_artifacts_error", lambda *_: "missing x")
    rc = migrator._run_command([str(executable)], "analyst", migrator.prepare_agent, "Module", "Submodule")
    assert rc == 1
    assert not pack.exists()
    assert pack.with_name("submodule-task-pack.rejected.md").read_text() == "# Pack"


def _write_scope_pack(migrator, backend_files=("backend/A.java",)) -> None:
    pack = migrator._task_spec_dir("Module", "Submodule") / "submodule-task-pack.md"
    pack.parent.mkdir(parents=True, exist_ok=True)
    listed = "\n".join(f"    - {name}" for name in backend_files)
    pack.write_text(f"scope_manifest:\n  assigned_agent: backend\n  new_files:\n    backend:\n{listed}\n")


def test_backend_without_deliverables_is_rejected(migrator_factory) -> None:
    migrator = migrator_factory()
    _write_scope_pack(migrator)
    migrator._implementation_started_at = time.time()
    assert migrator._agent_artifacts_error("Module", "Submodule", "backend").startswith("missing deliverables")
    assert migrator._agent_artifacts_error("Module", "Submodule", "frontend") == ""


def test_backend_accepts_code_or_noop_report(migrator_factory) -> None:
    migrator = migrator_factory()
    _write_scope_pack(migrator)
    migrator._implementation_started_at = time.time()
    code = migrator.paths.generated_root / "backend/A.java"
    code.parent.mkdir(parents=True)
    code.write_text("class A {}")
    assert migrator._agent_artifacts_error("Module", "Submodule", "backend") == ""
    code.unlink()
    report = migrator.paths.reports_dir("Module", "Submodule") / "backend-noop-report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("already satisfied")
    assert migrator._agent_artifacts_error("Module", "Submodule", "backend") == ""


def test_backend_with_empty_scope_needs_no_deliverable(migrator_factory) -> None:
    migrator = migrator_factory()
    pack = migrator._task_spec_dir("Module", "Submodule") / "submodule-task-pack.md"
    pack.parent.mkdir(parents=True, exist_ok=True)
    pack.write_text("scope_manifest:\n  assigned_agent: frontend\n  new_files:\n    frontend:\n    - web/a.ts\n")
    migrator._implementation_started_at = time.time()
    assert migrator._agent_artifacts_error("Module", "Submodule", "backend") == ""


@pytest.mark.parametrize(
    "tool_event,expected_rc",
    [
        ({"type": "tool.execution_start", "data": {"toolName": "codegraph_target-codegraph_search", "mcpServerName": "codegraph_target"}}, 0),
        ({"type": "tool.execution_start", "data": {"toolName": "bash", "arguments": {"command": "sh scripts/codegraph_cli.sh inspect --graph target -- query X"}}}, 0),
        ({"type": "tool.execution_start", "data": {"toolName": "codegraph_legacy-codegraph_search", "mcpServerName": "codegraph_legacy"}}, 1),
    ],
)
def test_copilot_runner_validates_target_graph_consultation(migrator_factory, monkeypatch, tmp_path, tool_event, expected_rc) -> None:
    migrator = migrator_factory()
    document = migrator.docs_root / "Module/Submodule.md"
    document.parent.mkdir(parents=True)
    document.write_text("# Specification\n\n## Business Logic\n\nThe submodule validates every invoice amount before posting.\n")
    executable = tmp_path / "copilot"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        f"print(json.dumps({tool_event!r}))\n"
        "print(json.dumps({'type':'result','sessionId':'s1','exitCode':0}))\n",
    )
    executable.chmod(0o755)
    monkeypatch.setattr(migrator, "_agent_model", lambda _: "gpt-5-mini")
    monkeypatch.setattr(migrator, "_agent_artifacts_error", lambda *_: "")
    rc = migrator._run_command(
        [str(executable), "--model", "gpt-5-mini", "--output-format", "json", "-p", "Generate task pack"],
        "analyst", "analyst", "Module", "Submodule",
    )
    assert rc == expected_rc


def test_previous_dashboard_instance_lock_is_recovered(tmp_path, monkeypatch) -> None:
    import workspace_lock as wl

    monkeypatch.setenv("SEM_INSTANCE", "dashboard")
    monkeypatch.setattr(wl.socket, "gethostname", lambda: "old-container")
    wl.acquire_workspace_lock(tmp_path, "migration", {"run_id": "r1"})
    monkeypatch.setattr(wl.socket, "gethostname", lambda: "new-container")

    assert wl.recover_previous_instance_lock(tmp_path, "cli") is None
    assert wl.read_workspace_lock(tmp_path) is not None
    assert wl.recover_previous_instance_lock(tmp_path, "dashboard")["run_id"] == "r1"
    assert wl.read_workspace_lock(tmp_path) is None

    wl.acquire_workspace_lock(tmp_path, "migration")
    assert wl.recover_previous_instance_lock(tmp_path, "dashboard") is None


def test_cost_calculation_is_disabled_by_default(monkeypatch) -> None:
    import headless_engine as he

    monkeypatch.delenv("SEM_COST_TRACKING", raising=False)
    assert he._cost_tracking_enabled() is False
    monkeypatch.setenv("SEM_COST_TRACKING", "1")
    assert he._cost_tracking_enabled() is True
