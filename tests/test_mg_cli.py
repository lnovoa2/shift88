from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml
from mg import (
    HeadlessMigrator,
    RunCommand,
    _docker_command_args,
    _rotate_host_logs,
    build_parser,
    run_host_docker,
)
from runtime_launcher_config import load_launcher_runtime_config, load_runtime_yaml


def write_runtime(path: Path) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "paths": {
                    "documentation": str(path.parent / "input" / "documentation"),
                    "output_root": str(path.parent / "output"),
                    "state_root": str(path.parent / "state"),
                },
                "launcher": {
                    "default_model": "sonnet",
                    "workflow_agents": {
                        "prepare": "analyst",
                        "implement": ["backend"],
                        "qa": "validator",
                        "fix": "fix",
                    },
                    "runners": {
                        "noop": {
                            "default_model": "sonnet",
                            "available_models": ["sonnet"],
                            "command": ["python3", "-c", "print('ok')"],
                        }
                    },
                    "agents": {
                        "analyst": {"runner": "noop", "model": "sonnet", "recipe": "orchestration/recipes/analyst.yaml"},
                        "backend": {"runner": "noop", "model": "sonnet", "recipe": "orchestration/recipes/backend.yaml"},
                        "validator": {"runner": "noop", "model": "sonnet", "recipe": "orchestration/recipes/validator.yaml"},
                        "fix": {"runner": "noop", "model": "sonnet", "recipe": "orchestration/recipes/fix.yaml"},
                    },
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def write_docs(root: Path) -> None:
    docs = root / "input" / "documentation"
    module_dir = docs / "02-Test Module"
    module_dir.mkdir(parents=True)
    (docs / "01-modulos-plataforma-json-extracted.json").write_text(
        json.dumps({"modules": [{"id": "mod_01", "title": "Test Module", "codigo": "TEST", "iterado": "1"}]}),
        encoding="utf-8",
    )
    (module_dir / "02-Test Module-submodulos-json-extracted.json").write_text(
        json.dumps({"submodules": [{"id": "sub_01", "title": "First Flow", "codigo": "FIRST"}]}),
        encoding="utf-8",
    )
    (module_dir / "First Flow.md").write_text("# First Flow\n", encoding="utf-8")


def test_runtime_yaml_contracts_use_copilot_and_instructions() -> None:
    root = Path(__file__).resolve().parents[1]
    from runtime_launcher_config import load_launcher_runtime_config

    runtime = load_launcher_runtime_config(root)
    # No bundled/default models: they come only from the agent's provider.
    assert set(runtime.runners) == {"copilot"} and runtime.runners["copilot"].available_models == []
    assert runtime.adapters["copilot"].validate(runtime) == []
    for rel in ("orchestration/runtime.config.yaml", "deployment/runtime.cloud.example.yaml"):
        launcher = yaml.safe_load((root / rel).read_text(encoding="utf-8"))["launcher"]
        assert "runners" not in launcher and "default_model" not in launcher
        for agent_config in launcher["agents"].values():
            assert agent_config["runner"] == "copilot" and agent_config["available_runners"] == ["copilot"]
            assert "instructions" in agent_config
            assert "rules" not in agent_config
            assert "model" not in agent_config


def test_config_edit_is_nested_subcommand() -> None:
    args = build_parser().parse_args(["config", "edit"])
    assert args.command == "config"
    assert args.config_command == "edit"


def test_cli_resolves_sem_project_root(tmp_path: Path, monkeypatch) -> None:
    from mg import project_root_from_args

    monkeypatch.setenv("SEM_PROJECT_ROOT", str(tmp_path))
    assert project_root_from_args() == tmp_path.resolve()
    assert project_root_from_args(str(tmp_path / "override")) == (tmp_path / "override").resolve()


def test_cli_shows_and_edits_external_runtime(tmp_path: Path, monkeypatch, capsys) -> None:
    from mg import ensure_default_config

    runtime = tmp_path / "external.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    monkeypatch.setenv("EDITOR", "test-editor")
    monkeypatch.delenv("VISUAL", raising=False)
    calls = []
    monkeypatch.setattr("subprocess.call", lambda command: calls.append(command) or 0)

    assert ensure_default_config(tmp_path) == runtime
    migrator = HeadlessMigrator(tmp_path)
    assert migrator.show_config() == 0
    assert f"runtime_config: {runtime}" in capsys.readouterr().out
    assert migrator.edit_config() == 0
    assert calls == [["test-editor", str(runtime)]]


def test_cli_container_runs_directly_with_sem_environment(tmp_path: Path, monkeypatch, capsys) -> None:
    from mg import main

    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    write_docs(tmp_path)
    monkeypatch.setenv("SEM_IN_CONTAINER", "1")
    monkeypatch.setenv("SEM_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    monkeypatch.setenv("MG_AUTH_ENABLED", "1")

    def unexpected_host_operation(*args):
        raise AssertionError("Container CLI must not use host env, auth or Docker routing")

    monkeypatch.setattr("mg.load_project_env", unexpected_host_operation)
    monkeypatch.setattr("mg.run_host_docker", unexpected_host_operation)
    monkeypatch.setattr("mg.doctor_host", unexpected_host_operation)
    monkeypatch.setattr("mg_auth.is_authenticated", unexpected_host_operation)

    assert main(["modules", "--json"]) == 0
    assert "Test Module" in capsys.readouterr().out
    assert main(["doctor"]) == 0
    assert f"runtime_config: {runtime}" in capsys.readouterr().out


def test_modules_and_first_pending_use_external_runtime_config(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    modules = migrator.modules()

    assert [module.title for module in modules] == ["Test Module"]
    module, submodule = migrator.first_pending()
    assert module is not None
    assert submodule is not None
    assert module.title == "Test Module"
    assert submodule.title == "First Flow"


def test_headless_recipe_prompt_includes_agent_role(tmp_path: Path, monkeypatch) -> None:
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    recipes = tmp_path / "orchestration" / "recipes"
    agents = tmp_path / "orchestration" / "agents"
    recipes.mkdir(parents=True)
    agents.mkdir(parents=True)
    (recipes / "backend.yaml").write_text(
        "prompt: |\n"
        "  Implement {{ module }} / {{ submodule }}\n",
        encoding="utf-8",
    )
    (agents / "backend.md").write_text("# Backend Agent\n\nPreserve backend role contract.", encoding="utf-8")

    migrator = HeadlessMigrator(tmp_path)
    prompt = migrator._recipe_prompt("backend", "ModuleA", "SubA")

    assert "## AGENT ROLE" in prompt
    assert "Preserve backend role contract." in prompt
    assert "Implement ModuleA / SubA" in prompt


def test_headless_start_fails_before_run_when_selected_model_is_unconfigured(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    runtime.write_text(
        yaml.safe_dump(
            {
                "paths": {
                    "documentation": str(tmp_path / "input" / "documentation"),
                    "output_root": str(tmp_path / "output"),
                    "state_root": str(tmp_path / "state"),
                },
                "launcher": {
                    "workflow_agents": {"prepare": "analyst", "implement": [], "qa": "validator", "fix": "fix"},
                    "agents": {
                        "analyst": {"runner": "copilot", "model": "gpt-5", "recipe": "orchestration/recipes/analyst.yaml"},
                        "validator": {"runner": "copilot", "model": "gpt-5", "recipe": "orchestration/recipes/validator.yaml"},
                        "fix": {"runner": "copilot", "model": "gpt-5", "recipe": "orchestration/recipes/fix.yaml"},
                    },
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    recipes = tmp_path / "orchestration" / "recipes"
    recipes.mkdir(parents=True)
    for name in ("analyst", "validator", "fix"):
        (recipes / f"{name}.yaml").write_text("prompt: test", encoding="utf-8")
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "github_pat_" + "T" * 30)
    import llm_settings
    monkeypatch.setattr(llm_settings, "cached_model_ids", lambda root, provider: ["glm-5.3"])

    migrator = HeadlessMigrator(tmp_path)

    try:
        migrator.start("Test Module", "First Flow")
    except Exception as exc:
        assert "Agent analyst: model `gpt-5` is not offered by GitHub Copilot" in str(exc)
    else:
        raise AssertionError("expected AI runtime configuration failure")
    assert not migrator.current_state_path.exists()



def test_headless_start_writes_terminal_summary_for_failed_run(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    monkeypatch.setattr("headless_engine.run_logrotate", lambda: None)

    migrator = HeadlessMigrator(tmp_path)
    monkeypatch.setattr(migrator, "_new_run_id", lambda: "run-current")
    monkeypatch.setattr(migrator, "_ai_runtime_configuration_errors", lambda fetch_missing=True: [])

    def fail_submodule(module, submodule):
        migrator._write_status_patch({"phase": "backend"})
        migrator._log("error: backend generation failed\n")
        return 7

    monkeypatch.setattr(migrator, "_run_submodule", fail_submodule)

    assert migrator.start("Test Module", "First Flow") == 7

    summary_path = tmp_path / "output" / "run-status" / "run-current" / "terminal-summary.json"
    payload = json.loads(summary_path.read_text(encoding="utf-8"))
    assert payload["run_id"] == "run-current"
    assert payload["terminal_status"] == "failed"
    assert payload["failure"]["phase"] == "backend"
    assert payload["failure"]["log_path"] == "output/logs/runs/run-current/launcher.log"
    assert "backend generation failed" in payload["failure"]["message"]
    assert any(step["agent"] == "backend" and step["status"] == "FAILED" for step in payload["steps"])
    run_dir = tmp_path / "output" / "logs" / "runs" / "run-current"
    for name in ("launcher.log", "live.log", "events.jsonl", "summary.md"):
        assert (run_dir / name).is_file(), name
    assert not (tmp_path / "logs").exists()


def test_headless_stop_targets_child_pid_and_marks_stopping(tmp_path: Path, monkeypatch) -> None:
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    migrator = HeadlessMigrator(tmp_path)
    migrator.current_state_path.parent.mkdir(parents=True)
    migrator.current_state_path.write_text(
        json.dumps({"status": "running", "run_id": "run-1", "pid": 111, "child_pid": 222}),
        encoding="utf-8",
    )
    killed = []

    def fake_kill(pid, sig):
        killed.append((pid, sig))

    monkeypatch.setattr("os.kill", fake_kill)

    assert migrator.stop("run-1") == 0

    state = json.loads(migrator.current_state_path.read_text(encoding="utf-8"))
    assert killed == [(222, 15)]
    assert state["status"] == "stopping"
    assert state["stop_requested"] is True


def test_start_resolution_resumes_failed_state(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator.state_root.mkdir(parents=True)
    migrator.current_state_path.write_text(
        json.dumps({"status": "failed", "module": "Test Module", "submodule": "First Flow"}),
        encoding="utf-8",
    )

    module, submodule = migrator._resolve_start_target("", "")

    assert module is not None
    assert submodule is not None
    assert module.title == "Test Module"
    assert submodule.title == "First Flow"


def test_start_resolution_resumes_terminalized_stopping_state(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator.state_root.mkdir(parents=True)
    migrator.current_state_path.write_text(
        json.dumps({
            "status": "stopping",
            "phase": "stopped",
            "stop_requested": True,
            "finished_at": "2026-10-13T15:09:13Z",
            "exit_code": -15,
            "module": "Test Module",
            "submodule": "First Flow",
        }),
        encoding="utf-8",
    )

    module, submodule = migrator._resolve_start_target("", "")

    assert module is not None
    assert submodule is not None
    assert module.title == "Test Module"
    assert submodule.title == "First Flow"
    assert migrator.next_target()["mode"] == "resume"
    assert migrator.state_data()["status"] == "stopped"



def test_codegraph_index_uses_scoped_mirror_sync(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    calls = []

    def fake_run_command(argv, label, agent, module, submodule, prepare_codegraph=True):
        calls.append({"argv": argv, "label": label, "prepare_codegraph": prepare_codegraph})
        return 0

    monkeypatch.setattr(migrator, "_run_command", fake_run_command)

    assert migrator._prepare_codegraph_index() == 0
    assert calls == [
        {"argv": [sys.executable, str(tmp_path / "scripts/codegraph_scope.py"), "sync", "--project-root", str(tmp_path)],
         "label": "codegraph sync context", "prepare_codegraph": False},
    ]


def test_simple_command_does_not_write_current_state(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)

    assert migrator._run_simple(["python3", "-c", "print('ok')"], "noop") == 0
    assert not migrator.current_state_path.exists()

def test_run_console_log_filters_non_warning_lines(tmp_path: Path, monkeypatch, capsys) -> None:
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator.run_id = "run-1"
    log_path = tmp_path / "launcher.log"
    with log_path.open("a", encoding="utf-8") as handle:
        migrator.log_handle = handle
        noisy_json = json.dumps({"type": "user", "content": "view_errors is a capability, not an error"}) + "\n"
        error_json = json.dumps({"type": "result", "is_error": True, "result": "Not logged in"}) + "\n"
        migrator._log("normal progress\n")
        migrator._log(noisy_json)
        migrator._log(error_json)
        migrator._log("warning: check this\n")
        migrator._log("[mg] end: command exit=1 elapsed=0.1s\n")
    migrator.log_handle = None

    output = capsys.readouterr().out
    assert "normal progress" not in output
    assert "view_errors" not in output
    assert "[mg] error: Not logged in" in output
    assert "warning: check this" in output
    assert "exit=1" in output
    log_text = log_path.read_text(encoding="utf-8")
    assert "normal progress" in log_text
    assert "view_errors is a capability" in log_text
    assert "Not logged in" in log_text

def test_clean_parser_selects_mode_and_options() -> None:
    default = build_parser().parse_args(["clean"])
    assert default.mode == "generated-only"
    assert default.dry_run is False

    args = build_parser().parse_args(["clean", "--full", "--dry-run", "--keep-token-usage"])
    assert args.mode == "full"
    assert args.dry_run is True
    assert args.keep_token_usage is True

    try:
        build_parser().parse_args(["clean", "--full", "--output-only"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("clean mode arguments should be mutually exclusive")


def test_docker_clean_routes_only_to_dashboard_with_matching_workspace(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    from types import SimpleNamespace

    import mg

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = workspace / "runtime.yaml"
    config.write_text("launcher: {}\n", encoding="utf-8")
    monkeypatch.setenv("MG_WORKSPACE", str(workspace))
    monkeypatch.setenv("MG_CONFIG", str(config))
    monkeypatch.setenv("USER", "tester")
    for name in ("MG_OUTPUT_HOST", "MG_PRE_MIGRATION_HOST", "MG_GENERATED_CODE_HOST",
                 "MG_LEGACY_GRAPH_HOST", "MG_TARGET_GRAPH_HOST"):
        monkeypatch.delenv(name, raising=False)

    def dashboard(container_id: str, root: Path) -> dict:
        from docker_workspace import DockerWorkspace
        return {"Id": container_id, "Mounts": [
            {"Type": "bind", "Source": str(source), "Destination": target}
            for target, source in DockerWorkspace.from_host(root, root / "runtime.yaml").mounts.items()
        ]}

    containers = [dashboard("other", tmp_path / "other"), dashboard("mine", workspace)]

    def fake_run(command, **_kwargs):
        if command[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=0, stdout="other\nmine\n", stderr="")
        if command[:2] == ["docker", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(containers), stderr="")
        raise AssertionError(command)

    calls = []
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "call", lambda command: calls.append(command) or 0)

    assert mg.run_host_docker(["clean", "--dry-run"]) == 0
    assert calls[-1][:2] == ["docker", "exec"]
    assert "mine" in calls[-1]

    containers[:] = [dashboard("other", tmp_path / "other")]
    assert mg.run_host_docker(["clean"]) == 0
    assert calls[-1][:2] == ["docker", "run"]
    assert f"type=bind,source={(workspace / 'pre-migration').resolve()},target=/app/pre-migration" in calls[-1]

    def unverifiable(command, **_kwargs):
        if command[:2] == ["docker", "ps"]:
            return SimpleNamespace(returncode=0, stdout="dashboard\n", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="denied")

    call_count = len(calls)
    monkeypatch.setattr(subprocess, "run", unverifiable)
    assert mg.run_host_docker(["clean"]) == 1
    assert len(calls) == call_count


@pytest.mark.parametrize("argv", [["clean", "--dry-run"], ["clean"]])
def test_docker_clean_never_mutates_host_before_active_guard(tmp_path: Path, monkeypatch, argv) -> None:
    from types import SimpleNamespace

    import mg

    config = tmp_path / "runtime.yaml"
    config.write_text("paths: {}\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    old_log = workspace / "output/logs/runs/old/launcher.log"
    old_log.parent.mkdir(parents=True)
    old_log.write_text("keep\n", encoding="utf-8")
    monkeypatch.setenv("MG_WORKSPACE", str(workspace))
    monkeypatch.setenv("MG_CONFIG", str(config))
    monkeypatch.setattr(mg.Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(mg, "_rotate_host_logs", lambda *_: pytest.fail("clean must not rotate host logs"))
    monkeypatch.setattr(mg.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    commands = []
    monkeypatch.setattr(mg.subprocess, "call", lambda command: commands.append(command) or 0)

    before = sorted(str(path.relative_to(workspace)) for path in workspace.rglob("*"))
    assert mg.run_host_docker(argv) == 0
    assert sorted(str(path.relative_to(workspace)) for path in workspace.rglob("*")) == before
    assert old_log.read_text(encoding="utf-8") == "keep\n"
    assert "-v" not in commands[0]

    state = workspace / "output/generated/.migration-state/current.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"status":"running","run_id":"active"}', encoding="utf-8")
    before = sorted(str(path.relative_to(workspace)) for path in workspace.rglob("*"))
    assert mg.run_host_docker(argv) == 1
    assert len(commands) == 1
    assert sorted(str(path.relative_to(workspace)) for path in workspace.rglob("*")) == before


@pytest.mark.parametrize("argv", [["modules"], ["start"], ["state"], ["logs"], ["stop"], ["config"], ["clean", "--dry-run"]])
def test_all_docker_commands_match_full_workspace_identity(tmp_path: Path, monkeypatch, argv) -> None:
    from types import SimpleNamespace

    import mg
    from docker_workspace import DockerWorkspace

    config = tmp_path / "runtime.yaml"
    config.write_text("paths: {}\n", encoding="utf-8")
    monkeypatch.setenv("MG_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("MG_CONFIG", str(config))
    expected = DockerWorkspace.from_host(tmp_path, config)
    mounts = [{"Type": "bind", "Source": str(source), "Destination": target} for target, source in expected.mounts.items()]
    foreign = [dict(mount) for mount in mounts]
    foreign[-1]["Source"] = str(tmp_path / "other-project.json")
    containers = [{"Id": "other", "Mounts": foreign}, {"Id": "mine", "Mounts": mounts}]
    monkeypatch.setattr(mg.subprocess, "run", lambda command, **_: SimpleNamespace(
        returncode=0, stdout="other\nmine\n" if command[1] == "ps" else json.dumps(containers), stderr=""))
    calls = []
    monkeypatch.setattr(mg.subprocess, "call", lambda command: calls.append(command) or 0)
    assert mg.run_host_docker(argv) == 0
    assert calls == [["docker", "exec", "-e", f"USER={mg.os.environ.get('USER') or 'sem'}", "mine", "mg", *argv]]


def test_standalone_start_and_clean_share_custom_mounts_and_container_environment(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    import mg

    config = tmp_path / "runtime.yaml"
    config.write_text("paths: {}\n", encoding="utf-8")
    (tmp_path / "project.config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("MG_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("MG_CONFIG", str(config))
    names = ("INPUT", "OUTPUT", "STATE", "PRE_MIGRATION", "LEGACY_CODE", "GENERATED_CODE", "LEGACY_GRAPH", "TARGET_GRAPH")
    for name in names:
        monkeypatch.setenv(f"MG_{name}_HOST", str(tmp_path / f"custom-{name.lower()}"))
    for name in ("LEGACY_CODE", "GENERATED_CODE", "LEGACY_GRAPH", "TARGET_GRAPH"):
        monkeypatch.setenv(f"MG_{name}_CONTAINER_PATH", f"/custom/{name.lower()}")
        monkeypatch.setenv(f"SEM_{name}_ROOT", "/foreign-host-path")
    monkeypatch.setenv("SEM_WORKSPACE_ROOT", "/foreign-host-workspace")
    monkeypatch.setenv("MG_LEGACY_LIBS_CONTAINER_PATH", "/custom/libs")
    monkeypatch.setattr(mg.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(mg, "_rotate_host_logs", lambda *_: None)
    commands = []
    monkeypatch.setattr(mg.subprocess, "call", lambda command: commands.append(command) or 0)
    assert mg.run_host_docker(["start"]) == 0
    assert mg.run_host_docker(["clean", "--dry-run"]) == 0
    start, clean = commands
    destinations = {
        "INPUT": "/app/input", "OUTPUT": "/app/output",
        "PRE_MIGRATION": "/app/pre-migration",
        **{name: f"/custom/{name.lower()}" for name in ("LEGACY_CODE", "GENERATED_CODE", "LEGACY_GRAPH", "TARGET_GRAPH")},
    }
    for name, target in destinations.items():
        source = tmp_path / f"custom-{name.lower()}"
        assert f"{source}:{target}" in start
        assert f"type=bind,source={source},target={target}" in clean
    for command in commands:
        assert "SEM_WORKSPACE_ROOT=/app" in command
        assert "SEM_LEGACY_LIBS_ROOT=/custom/libs" in command
        for name in ("LEGACY_CODE", "GENERATED_CODE", "LEGACY_GRAPH", "TARGET_GRAPH"):
            assert f"SEM_{name}_ROOT=/custom/{name.lower()}" in command
        assert not any("/foreign-host" in value for value in command)


def test_stop_state_resolution_uses_runtime_not_empty_state_directory(tmp_path: Path, monkeypatch, capsys) -> None:
    from types import SimpleNamespace

    import mg

    config = tmp_path / "runtime.yaml"
    config.write_text("paths: {}\n", encoding="utf-8")
    current = tmp_path / "external-generated/.migration-state/current.json"
    current.parent.mkdir(parents=True)
    current.write_text('{"status":"running","run_id":"active"}', encoding="utf-8")
    monkeypatch.setenv("MG_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("MG_CONFIG", str(config))
    monkeypatch.setenv("MG_GENERATED_CODE_HOST", str(tmp_path / "external-generated"))
    monkeypatch.setenv("MG_GENERATED_CODE_CONTAINER_PATH", "/custom/generated")
    monkeypatch.setattr(mg.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert mg._host_state_root(tmp_path) == current.parent
    assert mg.run_host_docker(["stop", "--run-id", "active"]) == 1
    assert "no matching migration container" in capsys.readouterr().err
    assert json.loads(current.read_text(encoding="utf-8"))["status"] == "running"
    config.write_text("paths:\n  state_root: /app/output/custom-state\n", encoding="utf-8")
    assert mg._host_state_root(tmp_path) == tmp_path / "output/custom-state"


def test_main_routes_supplied_argv_and_loads_workspace_env_first(tmp_path: Path, monkeypatch) -> None:
    import mg

    monkeypatch.setenv("MG_WORKSPACE", str(tmp_path))
    monkeypatch.delenv("SEM_IN_CONTAINER", raising=False)
    monkeypatch.setattr(mg, "_check_cli_auth", lambda: 0)
    monkeypatch.setattr(sys, "argv", ["mg", "clean", "--full"])
    roots, commands = [], []
    monkeypatch.setattr(mg, "load_project_env", lambda root: roots.append(root))
    monkeypatch.setattr(mg, "run_host_docker", lambda command: commands.append(command) or 0)
    assert mg.main(["state", "--run-id", "supplied"]) == 0
    assert commands == [["state", "--run-id", "supplied"]]
    assert roots[0] == tmp_path


def test_clean_refuses_runtime_paths_outside_persistent_output(tmp_path: Path, monkeypatch) -> None:
    import mg

    config = tmp_path / "runtime.yaml"
    config.write_text("paths:\n  output_root: /foreign/workspace\n", encoding="utf-8")
    monkeypatch.setenv("MG_WORKSPACE", str(tmp_path / "empty"))
    monkeypatch.setenv("MG_CONFIG", str(config))
    monkeypatch.setattr(mg.subprocess, "run", lambda *_a, **_k: pytest.fail("must reject before Docker"))
    assert mg.run_host_docker(["clean"]) == 1
    assert not (tmp_path / "empty").exists()


def test_host_cli_always_routes_to_docker_even_if_opt_out_is_set(tmp_path: Path, monkeypatch) -> None:
    import mg

    monkeypatch.setenv("MG_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("MG_USE_DOCKER", "0")
    monkeypatch.delenv("SEM_IN_CONTAINER", raising=False)
    monkeypatch.setattr(mg, "_check_cli_auth", lambda: 0)
    monkeypatch.setattr(mg, "load_project_env", lambda _: {})
    monkeypatch.setattr(mg, "HeadlessMigrator", lambda *_a, **_k: pytest.fail("must not run outside the container"))
    commands = []
    monkeypatch.setattr(mg, "run_host_docker", lambda command: commands.append(command) or 0)
    assert mg.main(["state"]) == 0
    assert commands == [["state"]]


def test_unlock_recovers_matching_active_run_only(tmp_path: Path, monkeypatch, capsys) -> None:
    from types import SimpleNamespace

    import mg
    import workspace_lock

    owner = {"token": "exact", "run_id": "abandoned"}
    monkeypatch.setattr(workspace_lock, "read_workspace_lock", lambda _: owner)
    monkeypatch.setattr(workspace_lock, "recover_abandoned_workspace_lock", lambda *_a, **_k: owner)
    patches, events = [], []
    state = {"run_id": "abandoned", "status": "running"}
    migrator = SimpleNamespace(
        paths=SimpleNamespace(pre_migration_root=tmp_path),
        current_state_path=tmp_path / "current.json",
        _read_json=lambda _: state,
        _write_status_patch=patches.append,
        _append_event=lambda *args, **kwargs: events.append((args, kwargs)),
    )
    assert mg._unlock_workspace(migrator, "", False) == 1
    assert "exact" in capsys.readouterr().out
    assert mg._unlock_workspace(migrator, "exact", True) == 0
    assert patches[0]["status"] == "stale"
    assert events[0][0][0] == "workspace_lock_recovered"
    state["run_id"] = "different"
    assert mg._unlock_workspace(migrator, "exact", True) == 0
    assert len(patches) == 1


def test_doctor_parser() -> None:
    args = build_parser().parse_args(["doctor"])
    assert args.command == "doctor"


def test_rotate_host_logs_prunes_old_runs(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "workspace"
    runs = workspace / "logs" / "runs"
    old_run = runs / "old-run"
    keep_run = runs / "keep-run"
    current_run = runs / "current-run"
    for run_dir in (old_run, keep_run, current_run):
        run_dir.mkdir(parents=True)
        (run_dir / "launcher.log").write_text("log\n", encoding="utf-8")
    state = workspace / "output" / "generated" / ".migration-state"
    state.mkdir(parents=True)
    (state / "current.json").write_text(json.dumps({"run_id": "current-run"}), encoding="utf-8")

    old_time = 1000
    keep_time = 2000
    current_time = 3000
    for path, mtime in ((old_run, old_time), (keep_run, keep_time), (current_run, current_time)):
        path.touch()
        import os
        os.utime(path, (mtime, mtime))

    monkeypatch.setenv("MG_LOG_RETENTION_DAYS", "0")
    monkeypatch.setenv("MG_LOG_MAX_RUNS", "1")
    monkeypatch.setattr("time.time", lambda: current_time + 10)

    _rotate_host_logs(workspace)

    assert not old_run.exists()
    assert not keep_run.exists()
    assert current_run.exists()


def test_docker_command_args_strip_host_only_flags() -> None:
    assert _docker_command_args(["--docker", "--project-root", "/tmp/x", "modules"]) == ["modules"]
    assert _docker_command_args(["--docker", "--project-root=/tmp/x", "start"]) == ["start"]


def test_run_host_docker_start_labels_container(tmp_path: Path, monkeypatch) -> None:
    import subprocess as _subprocess
    from types import SimpleNamespace

    config = tmp_path / "runtime.yaml"
    config.write_text("paths: {}\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    calls = []

    def fake_call(command):
        calls.append(command)
        return 0

    def fake_run(command, **_kwargs):
        # Simulate no running dashboard container so the test always takes the
        # `docker run --rm` path, regardless of the host environment.
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setenv("MG_IMAGE", "sem:test")
    monkeypatch.setenv("MG_WORKSPACE", str(workspace))
    monkeypatch.setenv("MG_CONFIG", str(config))
    monkeypatch.setenv("USER", "tester")
    monkeypatch.setattr("subprocess.call", fake_call)
    monkeypatch.setattr(_subprocess, "run", fake_run)

    assert run_host_docker(["--docker", "start", "--module", "Core"]) == 0

    command = calls[0]
    assert command[:3] == ["docker", "run", "--rm"]
    assert "--docker" not in command
    assert "--name" in command
    assert "sem:test" in command
    assert command[-3:] == ["start", "--module", "Core"]
    assert any(item.startswith("com.sem.workspace_hash=") for item in command)
    assert not any(item.endswith(":/app/state") for item in command)
    assert "SEM_IN_CONTAINER=1" in command
    assert "SEM_PROJECT_ROOT=/app" in command
    assert "SEM_RUNTIME_CONFIG=/config/runtime.yaml" in command
    assert f"SEM_DOCKER_CONTAINER_NAME={command[command.index('--name') + 1]}" in command


def test_run_host_docker_stop_uses_host_docker(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "runtime.yaml"
    config.write_text("paths: {}\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    state = workspace / "output" / "generated" / ".migration-state" / "current.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"status": "running", "run_id": "run-1", "container_name": "sem-tester-abc"}), encoding="utf-8")
    calls = []

    class Result:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(command, **kwargs):
        calls.append(command)
        if "label=com.docker.compose.service=mg" in command:
            return Result()
        if command[:2] == ["docker", "inspect"]:
            from docker_workspace import DockerWorkspace
            return Result(stdout=json.dumps([{"Mounts": [
                {"Type": "bind", "Source": str(source), "Destination": target}
                for target, source in DockerWorkspace.from_host(workspace, config).mounts.items()
            ]}]))
        if command[:3] == ["docker", "ps", "-q"]:
            return Result(stdout="container-1\n")
        return Result()

    monkeypatch.setenv("MG_WORKSPACE", str(workspace))
    monkeypatch.setenv("MG_CONFIG", str(config))
    monkeypatch.setenv("USER", "tester")
    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("headless_engine.run_logrotate", lambda: None)

    assert run_host_docker(["--docker", "stop", "--run-id", "run-1"]) == 0

    assert calls[0][:3] == ["docker", "ps", "-q"]
    assert calls[3] == ["docker", "exec", "container-1", "mg", "stop", "--run-id", "run-1"]
    assert calls[4] == ["docker", "stop", "container-1"]
    stopped_state = json.loads(state.read_text(encoding="utf-8"))
    assert stopped_state["status"] == "stopped"
    assert stopped_state["stop_requested"] is True
    assert (workspace / "output" / "run-status" / "run-1" / "terminal-summary.json").exists()

def test_runtime_config_directory_error(tmp_path: Path, monkeypatch) -> None:
    runtime_dir = tmp_path / "runtime.yaml"
    runtime_dir.mkdir()
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime_dir))

    try:
        load_runtime_yaml(tmp_path)
    except IsADirectoryError as exc:
        assert "expected a YAML file" in str(exc)
    else:
        raise AssertionError("expected IsADirectoryError")


def test_runtime_config_uses_agent_instructions_with_legacy_rules_fallback(tmp_path: Path, monkeypatch) -> None:
    runtime = tmp_path / "runtime.yaml"
    runtime.write_text(
        yaml.safe_dump(
            {
                "paths": {},
                "launcher": {
                    "default_model": "sonnet",
                    "runners": {"noop": {"command": ["true"], "default_model": "sonnet"}},
                    "agents": {
                        "analyst": {
                            "runner": "noop",
                            "instructions": "orchestration/agents/analyst.md",
                        },
                        "backend": {
                            "runner": "noop",
                            "rules": "orchestration/agents/backend.md",
                        },
                    },
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    config = load_launcher_runtime_config(tmp_path)

    assert config.agents["analyst"].instructions == "orchestration/agents/analyst.md"
    assert config.agents["backend"].instructions == "orchestration/agents/backend.md"

def test_state_without_modules_reports_none(tmp_path: Path, monkeypatch, capsys) -> None:
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)

    assert migrator.state() == 0
    output = capsys.readouterr().out
    assert "status: not_started" in output
    assert "next_module: none" in output


def test_spend_parser_supports_json() -> None:
    args = build_parser().parse_args(["spend", "--json"])
    assert args.command == "spend"
    assert args.as_json is True


def test_record_usage_from_line_writes_shared_usage_files(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SEM_COST_TRACKING", "1")
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator.run_id = "run-1"
    line = json.dumps({
        "type": "result",
        "message_id": "msg-1",
        "usage": {"input_tokens": 10, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 3, "output_tokens": 5},
        "total_cost_usd": 0.001,
    })

    migrator._record_usage_from_line(line, "analyst · First Flow", "analyst", "Test Module", "First Flow", "sonnet")

    state = json.loads(migrator.token_usage_state_path.read_text(encoding="utf-8"))
    assert state["total"]["total_tokens"] == 20
    assert state["total"]["reported_cost_usd"] == 0.001
    assert state["sonnet"]["total_tokens"] == 20
    events = migrator.token_usage_events_path.read_text(encoding="utf-8").splitlines()
    assert len(events) == 1


def test_spend_rebuilds_usage_files_from_run_logs(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("SEM_COST_TRACKING", "1")
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    run_dir = tmp_path / "output" / "logs" / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    # runs/current -> run-1 must not make the same launcher.log count twice.
    (run_dir.parent / "current").symlink_to("run-1", target_is_directory=True)
    (run_dir / "launcher.log").write_text(
        json.dumps({
            "type": "result",
            "message_id": "msg-1",
            "usage": {"input_tokens": 7, "output_tokens": 4},
            "total_cost_usd": 0.002,
        }) + "\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "state" / "runs" / "run-1"
    state_dir.mkdir(parents=True)
    (state_dir / "status.json").write_text(
        json.dumps({"module": "Test Module", "submodule": "First Flow", "phase": "analyst"}),
        encoding="utf-8",
    )

    migrator = HeadlessMigrator(tmp_path)
    assert migrator.spend(as_json=True) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "logs+runs"
    assert payload["total"]["total_tokens"] == 11
    assert payload["total"]["reported_cost_usd"] == 0.002
    assert migrator.token_usage_state_path.exists()
    assert migrator.token_usage_events_path.exists()


def test_spend_uses_usage_events_as_primary_source(tmp_path: Path, monkeypatch, capsys) -> None:
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator.token_usage_events_path.parent.mkdir(parents=True)
    migrator.token_usage_events_path.write_text(
        json.dumps({
            "run_id": "run-1",
            "line_number": 1,
            "request": {"message_id": "msg-1", "event_type": "result"},
            "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5, "usage_events": 1},
            "sonnet_usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5, "usage_events": 1},
        }) + "\n",
        encoding="utf-8",
    )

    assert migrator.spend(as_json=True) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "events_file"
    assert payload["total"]["total_tokens"] == 5
    assert json.loads(migrator.token_usage_state_path.read_text(encoding="utf-8"))["total"]["total_tokens"] == 5


def test_abort_parser_supports_listing_and_reopen() -> None:
    args = build_parser().parse_args(["aborts", "--json", "--reopenable"])
    assert args.command == "aborts"
    assert args.as_json is True
    assert args.reopenable is True

    reopen = build_parser().parse_args([
        "reopen-abort",
        "--module",
        "Test Module",
        "--submodule",
        "First Flow",
        "--scope",
        "implement",
    ])
    assert reopen.command == "reopen-abort"
    assert reopen.module == "Test Module"
    assert reopen.submodule == "First Flow"
    assert reopen.scope == "implement"


def test_unresolved_abort_is_pending_even_when_done_marker_exists(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator._mark_done("02-Test Module", "First Flow", "qa-fix-loop")
    report_dir = tmp_path / "output" / "generated" / "reports" / "02-Test Module" / "First Flow"
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    report_dir.mkdir(parents=True)
    spec_dir.mkdir(parents=True)
    (report_dir / "migration-abort.md").write_text("# Migration Abort\n", encoding="utf-8")
    (spec_dir / "defect-report.md").write_text("# Defect Report\n", encoding="utf-8")

    module, submodule = migrator.first_pending()

    assert module is not None
    assert submodule is not None
    assert module.title == "Test Module"
    assert submodule.title == "First Flow"
    assert migrator.abort_records()[0].reopenable is True


def test_passed_abort_is_not_pending_when_done_marker_exists(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator._mark_done("02-Test Module", "First Flow", "qa-fix-loop")
    report_dir = tmp_path / "output" / "generated" / "reports" / "02-Test Module" / "First Flow"
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    report_dir.mkdir(parents=True)
    spec_dir.mkdir(parents=True)
    (report_dir / "migration-abort.md").write_text("# Migration Abort\n", encoding="utf-8")
    (spec_dir / "validation-report.md").write_text("Status: PASSED\n", encoding="utf-8")

    module, submodule = migrator.first_pending()

    assert module is None
    assert submodule is None
    assert migrator.abort_records()[0].reopenable is False


def test_passed_validation_report_with_out_of_scope_failures_closes_abort(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator._mark_done("02-Test Module", "First Flow", "qa-fix-loop")
    report_dir = tmp_path / "output" / "generated" / "reports" / "02-Test Module" / "First Flow"
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    report_dir.mkdir(parents=True)
    spec_dir.mkdir(parents=True)
    (report_dir / "migration-abort.md").write_text("# Migration Abort\n", encoding="utf-8")
    (spec_dir / "validation-report.md").write_text(
        "| Field | Value |\n"
        "|-------|-------|\n"
        "| Status | **PASSED** |\n\n"
        "Regression suite: 70 passed, 3 failed in pre-existing unrelated tests.\n",
        encoding="utf-8",
    )

    assert migrator._qa_report_status("02-Test Module", "First Flow") == "passed"
    assert migrator._qa_report_outcome("02-Test Module", "First Flow") == "passed"
    assert migrator.abort_records()[0].reopenable is False



def test_passed_validation_with_explicit_deferred_work_stays_pending(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator._mark_done("02-Test Module", "First Flow", "qa-fix-loop")
    report_dir = tmp_path / "output" / "generated" / "reports" / "02-Test Module" / "First Flow"
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    report_dir.mkdir(parents=True)
    spec_dir.mkdir(parents=True)
    (report_dir / "migration-abort.md").write_text("# Migration Abort\n", encoding="utf-8")
    (spec_dir / "submodule-task-pack.md").write_text(
        "# Submodule Task Pack\n\n"
        "```yaml\n"
        "scope_manifest:\n"
        "  assigned_agent: frontend\n"
        "  new_files:\n"
        "    frontend: []\n"
        "  modify_files:\n"
        "    frontend: []\n"
        "  completion_scope: partial\n"
        "  deferred_work:\n"
        "    - submodule: First Flow\n"
        "      paths:\n"
        "        - output/generated/flutter/lib/ui/views/first_flow_screen.dart\n"
        "  out_of_scope:\n"
        "    - output/generated/flutter/lib/ui/views/first_flow_screen.dart\n"
        "```\n",
        encoding="utf-8",
    )
    (spec_dir / "validation-report.md").write_text("Status: PASSED\n", encoding="utf-8")

    assert migrator._scope_manifest_has_deferred_target_work("02-Test Module", "First Flow") is True
    assert migrator._qa_report_status("02-Test Module", "First Flow") == "deferred"
    assert migrator._qa_report_outcome("02-Test Module", "First Flow") == "deferred"
    assert migrator.abort_records()[0].reopenable is True
    module, submodule = migrator.first_pending()
    assert module is not None
    assert submodule is not None
    assert submodule.title == "First Flow"


def test_passed_validation_with_plain_out_of_scope_still_closes(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator._mark_done("02-Test Module", "First Flow", "qa-fix-loop")
    report_dir = tmp_path / "output" / "generated" / "reports" / "02-Test Module" / "First Flow"
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    report_dir.mkdir(parents=True)
    spec_dir.mkdir(parents=True)
    (report_dir / "migration-abort.md").write_text("# Migration Abort\n", encoding="utf-8")
    (spec_dir / "submodule-task-pack.md").write_text(
        "# Submodule Task Pack\n\n"
        "```yaml\n"
        "scope_manifest:\n"
        "  assigned_agent: frontend\n"
        "  out_of_scope:\n"
        "    - output/generated/flutter/lib/services/other_service.dart\n"
        "```\n",
        encoding="utf-8",
    )
    (spec_dir / "validation-report.md").write_text("Status: PASSED\n", encoding="utf-8")

    assert migrator._scope_manifest_has_deferred_target_work("02-Test Module", "First Flow") is False
    assert migrator._qa_report_status("02-Test Module", "First Flow") == "passed"
    assert migrator.abort_records()[0].reopenable is False

def _write_out_of_scope_pack(tmp_path: Path, out_of_scope_yaml: str) -> None:
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    report_dir = tmp_path / "output" / "generated" / "reports" / "02-Test Module" / "First Flow"
    spec_dir.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "migration-abort.md").write_text("# Migration Abort\n", encoding="utf-8")
    (spec_dir / "submodule-task-pack.md").write_text(
        "# Submodule Task Pack\n\n```yaml\nscope_manifest:\n  assigned_agent: backend\n  out_of_scope:\n"
        + out_of_scope_yaml
        + "```\n",
        encoding="utf-8",
    )
    (spec_dir / "validation-report.md").write_text("Status: PASSED\n", encoding="utf-8")


def _migrator_with_two_submodules(tmp_path: Path, monkeypatch) -> HeadlessMigrator:
    write_docs(tmp_path)
    module_dir = tmp_path / "input" / "documentation" / "02-Test Module"
    (module_dir / "02-Test Module-submodulos-json-extracted.json").write_text(
        json.dumps({"submodules": [
            {"id": "sub_01", "title": "First Flow", "codigo": "FIRST"},
            {"id": "sub_02", "title": "Currency Adapters", "codigo": "CURR"},
        ]}),
        encoding="utf-8",
    )
    (module_dir / "Currency Adapters.md").write_text("# Currency Adapters\n", encoding="utf-8")
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    return HeadlessMigrator(tmp_path)


def test_out_of_scope_deferred_to_successor_pack_keeps_submodule_deferred(tmp_path: Path, monkeypatch) -> None:
    migrator = _migrator_with_two_submodules(tmp_path, monkeypatch)
    _write_out_of_scope_pack(
        tmp_path,
        "    - target: output/generated/lib/src/main/java/app/CurrencyExchangeService.java\n"
        "      legacy: CambioMoneda\n"
        "      gap: G-1 needs adapter design; owner backend successor pack; trigger: this pack validated.\n",
    )

    manifest = migrator._read_scope_manifest("02-Test Module", "First Flow")
    assert manifest["out_of_scope"][0]["legacy"] == "CambioMoneda"
    assert len(migrator._orphan_out_of_scope_items("02-Test Module", "First Flow", manifest)) == 1
    assert migrator._qa_report_status("02-Test Module", "First Flow") == "deferred"
    assert migrator._qa_report_outcome("02-Test Module", "First Flow") == "deferred"
    assert migrator._needs_replan("02-Test Module", "First Flow") is True
    assert migrator.abort_records()[0].reopenable is True


def test_out_of_scope_owned_by_existing_submodule_or_external_evidence_passes(tmp_path: Path, monkeypatch) -> None:
    migrator = _migrator_with_two_submodules(tmp_path, monkeypatch)
    existing = tmp_path / "output" / "generated" / "lib" / "Done.java"
    existing.parent.mkdir(parents=True)
    existing.write_text("class Done {}\n", encoding="utf-8")
    _write_out_of_scope_pack(
        tmp_path,
        "    - \"Exchange adapter -> successor pack in submodule Currency Adapters\"\n"
        "    - \"Admin SQL -> next pack once external evidence conf_admin.xml is provided\"\n"
        "    - \"Decorator -> next pack: output/generated/lib/Done.java\"\n",
    )

    manifest = migrator._read_scope_manifest("02-Test Module", "First Flow")
    assert migrator._orphan_out_of_scope_items("02-Test Module", "First Flow", manifest) == []
    assert migrator._qa_report_status("02-Test Module", "First Flow") == "passed"
    assert migrator._needs_replan("02-Test Module", "First Flow") is False


def test_reopen_deferred_scope_replans_from_analyst(tmp_path: Path, monkeypatch) -> None:
    migrator = _migrator_with_two_submodules(tmp_path, monkeypatch)
    for agent in ("analyst", "backend", "validator"):
        migrator._mark_done("02-Test Module", "First Flow", agent)
    _write_out_of_scope_pack(tmp_path, "    - \"Stored-procedure adapters -> successor pack 'sp-tier-adapters'\"\n")

    migrator._reopen_deferred_phase("02-Test Module", "First Flow")

    assert not migrator._is_done("02-Test Module", "First Flow", "analyst")
    assert not migrator._is_done("02-Test Module", "First Flow", "backend")
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    assert not (spec_dir / "validation-report.md").exists()


def test_blocked_report_with_deferred_scope_marker_is_deferred(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    migrator = HeadlessMigrator(tmp_path)
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    spec_dir.mkdir(parents=True)
    (spec_dir / "blocked-report.md").write_text("Status: BLOCKED\nDEFERRED_SCOPE_WORK\n- CambioMoneda\n", encoding="utf-8")

    assert migrator._qa_report_status("02-Test Module", "First Flow") == "deferred"


def test_reopen_abort_removes_requested_scope_done_markers(tmp_path: Path, monkeypatch, capsys) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    for agent in ("qa-fix-loop", "validator", "fix", "backend", "analyst"):
        migrator._mark_done("02-Test Module", "First Flow", agent)
    report_dir = tmp_path / "output" / "generated" / "reports" / "02-Test Module" / "First Flow"
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    report_dir.mkdir(parents=True)
    spec_dir.mkdir(parents=True)
    (report_dir / "migration-abort.md").write_text("# Migration Abort\n", encoding="utf-8")
    (spec_dir / "blocked-report.md").write_text("Status: BLOCKED\n", encoding="utf-8")

    assert migrator.reopen_abort("Test", "First", scope="implement") == 0

    output = capsys.readouterr().out
    assert "reopened: 02-Test Module / First Flow" in output
    assert not migrator._is_done("02-Test Module", "First Flow", "qa-fix-loop")
    assert not migrator._is_done("02-Test Module", "First Flow", "validator")
    assert not migrator._is_done("02-Test Module", "First Flow", "fix")
    assert not migrator._is_done("02-Test Module", "First Flow", "backend")
    assert migrator._is_done("02-Test Module", "First Flow", "analyst")



def test_first_pending_retries_aborts_after_new_submodules(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    module_dir = tmp_path / "input" / "documentation" / "02-Test Module"
    (module_dir / "Second Flow.md").write_text("# Second Flow\n", encoding="utf-8")
    (module_dir / "02-Test Module-submodulos-json-extracted.json").write_text(
        json.dumps({
            "submodules": [
                {"id": "sub_01", "title": "First Flow", "codigo": "FIRST"},
                {"id": "sub_02", "title": "Second Flow", "codigo": "SECOND"},
            ]
        }),
        encoding="utf-8",
    )
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator._mark_done("02-Test Module", "First Flow", "qa-fix-loop")
    report_dir = tmp_path / "output" / "generated" / "reports" / "02-Test Module" / "First Flow"
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    report_dir.mkdir(parents=True)
    spec_dir.mkdir(parents=True)
    (report_dir / "migration-abort.md").write_text("# Migration Abort\n", encoding="utf-8")
    (spec_dir / "defect-report.md").write_text("Status: FAILED\n", encoding="utf-8")

    module, submodule = migrator.first_pending()

    assert module is not None
    assert submodule is not None
    assert submodule.title == "Second Flow"

    migrator._mark_done("02-Test Module", "Second Flow", "qa-fix-loop")
    module, submodule = migrator.first_pending()

    assert module is not None
    assert submodule is not None
    assert submodule.title == "First Flow"


def test_qa_fix_loop_defers_dependency_block_without_fixing(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    monkeypatch.setattr(migrator, "_load_qa_fix_max_iterations", lambda default=3: 2)
    calls = []

    def fake_run_command(argv, label, agent, module, submodule, prepare_codegraph=True):
        calls.append(agent or label)
        if agent == "validator":
            spec_dir = migrator._task_spec_dir(module, submodule)
            spec_dir.mkdir(parents=True)
            (spec_dir / "blocked-report.md").write_text(
                "Status: BLOCKED\nReason: BLOCKED_BY_DEPENDENCY future submodule required\n",
                encoding="utf-8",
            )
        return 0

    monkeypatch.setattr(migrator, "_run_command", fake_run_command)

    rc = migrator._run_qa_fix_loop(RunCommand("QA", ["__qa_fix_loop__"], "qa-fix-loop", "02-Test Module", "First Flow"))

    assert rc == 0
    assert calls == ["codegraph sync context", "validator"]
    assert migrator._abort_report_path("02-Test Module", "First Flow").exists()
    assert not migrator._is_done("02-Test Module", "First Flow", "qa-fix-loop")


def test_qa_fix_loop_routes_fixable_blocked_report_to_fix(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    monkeypatch.setattr(migrator, "_load_qa_fix_max_iterations", lambda default=3: 1)
    calls = []

    def fake_run_command(argv, label, agent, module, submodule, prepare_codegraph=True):
        calls.append(agent or label)
        spec_dir = migrator._task_spec_dir(module, submodule)
        spec_dir.mkdir(parents=True, exist_ok=True)
        if agent == "validator" and calls.count("validator") == 1:
            (spec_dir / "blocked-report.md").write_text(
                "Status: BLOCKED_WITH_FIXABLE_FINDINGS\n\n## Fixable findings\n- Missing test\n",
                encoding="utf-8",
            )
        elif agent == "validator":
            (spec_dir / "validation-report.md").write_text("Status: PASSED\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(migrator, "_run_command", fake_run_command)

    rc = migrator._run_qa_fix_loop(RunCommand("QA", ["__qa_fix_loop__"], "qa-fix-loop", "02-Test Module", "First Flow"))

    assert rc == 0
    assert calls == ["codegraph sync context", "validator", "codegraph sync context", "fix", "codegraph sync generated", "codegraph sync context", "validator"]
    assert migrator._is_done("02-Test Module", "First Flow", "qa-fix-loop")


def test_qa_fix_loop_exhaustion_leaves_abort_pending_and_stops_migration(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    monkeypatch.setattr(migrator, "_load_qa_fix_max_iterations", lambda default=3: 1)
    calls = []

    def fake_run_command(argv, label, agent, module, submodule, prepare_codegraph=True):
        calls.append(agent or label)
        if agent == "validator":
            spec_dir = migrator._task_spec_dir(module, submodule)
            spec_dir.mkdir(parents=True, exist_ok=True)
            (spec_dir / "defect-report.md").write_text("Status: FAILED\n- Still failing\n", encoding="utf-8")
        return 0

    monkeypatch.setattr(migrator, "_run_command", fake_run_command)

    rc = migrator._run_qa_fix_loop(RunCommand("QA", ["__qa_fix_loop__"], "qa-fix-loop", "02-Test Module", "First Flow"))

    assert rc == 1
    assert calls == ["codegraph sync context", "validator", "codegraph sync context", "fix", "codegraph sync generated", "codegraph sync context", "validator"]
    assert migrator._abort_report_path("02-Test Module", "First Flow").exists()
    assert not migrator._is_done("02-Test Module", "First Flow", "qa-fix-loop")



def test_qa_fix_loop_plain_blocked_report_stops_without_fix(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    monkeypatch.setattr(migrator, "_load_qa_fix_max_iterations", lambda default=3: 2)
    calls = []

    def fake_run_command(argv, label, agent, module, submodule, prepare_codegraph=True):
        calls.append(agent or label)
        if agent == "validator":
            spec_dir = migrator._task_spec_dir(module, submodule)
            spec_dir.mkdir(parents=True, exist_ok=True)
            (spec_dir / "blocked-report.md").write_text(
                "Status: BLOCKED\nReason: session expired while validating\n",
                encoding="utf-8",
            )
        return 0

    monkeypatch.setattr(migrator, "_run_command", fake_run_command)

    rc = migrator._run_qa_fix_loop(RunCommand("QA", ["__qa_fix_loop__"], "qa-fix-loop", "02-Test Module", "First Flow"))

    assert rc == 1
    assert calls == ["codegraph sync context", "validator"]
    assert migrator._abort_report_path("02-Test Module", "First Flow").exists()
    assert not migrator._is_done("02-Test Module", "First Flow", "qa-fix-loop")



def test_qa_fix_loop_environment_failed_blocked_report_stops_without_fix(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    monkeypatch.setattr(migrator, "_load_qa_fix_max_iterations", lambda default=3: 2)
    calls = []

    def fake_run_command(argv, label, agent, module, submodule, prepare_codegraph=True):
        calls.append(agent or label)
        if agent == "validator":
            spec_dir = migrator._task_spec_dir(module, submodule)
            spec_dir.mkdir(parents=True, exist_ok=True)
            (spec_dir / "blocked-report.md").write_text(
                "Status: BLOCKED\nReason: FAILED because session expired during tool connection\n",
                encoding="utf-8",
            )
        return 0

    monkeypatch.setattr(migrator, "_run_command", fake_run_command)

    rc = migrator._run_qa_fix_loop(RunCommand("QA", ["__qa_fix_loop__"], "qa-fix-loop", "02-Test Module", "First Flow"))

    assert rc == 1
    assert calls == ["codegraph sync context", "validator"]
    assert migrator._abort_report_path("02-Test Module", "First Flow").exists()
    assert not migrator._is_done("02-Test Module", "First Flow", "qa-fix-loop")



def test_terminal_summary_does_not_mark_unresolved_abort_qa_loop_ok(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    migrator._mark_done("02-Test Module", "First Flow", "qa-fix-loop")
    report_dir = tmp_path / "output" / "generated" / "reports" / "02-Test Module" / "First Flow"
    spec_dir = tmp_path / "output" / "generated" / "specs" / "02-Test Module" / "First Flow"
    report_dir.mkdir(parents=True)
    spec_dir.mkdir(parents=True)
    (report_dir / "migration-abort.md").write_text("# Migration Abort\n", encoding="utf-8")
    (spec_dir / "blocked-report.md").write_text("Status: BLOCKED_BY_ENVIRONMENT\n", encoding="utf-8")

    steps = migrator._terminal_summary_steps("02-Test Module", "First Flow", 1, "validator", False)

    qa_step = next(step for step in steps if step["agent"] == "qa-fix-loop")
    assert qa_step["status"] != "OK"




def test_agent_runner_honours_dashboard_override(tmp_path: Path) -> None:
    from types import SimpleNamespace

    migrator = HeadlessMigrator.__new__(HeadlessMigrator)
    migrator.project_root = tmp_path
    migrator.runtime = SimpleNamespace(
        agents={"backend": SimpleNamespace(runner="default-runner")},
        runners={"default-runner": object(), "copilot": object()},
    )
    (tmp_path / "project.config.json").write_text(json.dumps({"agents": {"runners": {"backend": "copilot"}}}))
    assert migrator._agent_runner("backend") == "copilot"

    (tmp_path / "project.config.json").write_text(json.dumps({"agents": {"runners": {"backend": "unknown"}}}))
    assert migrator._agent_runner("backend") == "default-runner"

    (tmp_path / "project.config.json").write_text("{}")
    assert migrator._agent_runner("backend") == "default-runner"


def test_qa_fix_loop_keeps_gate_rejections_for_the_loop(tmp_path: Path, monkeypatch) -> None:
    import headless_engine

    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))

    migrator = HeadlessMigrator(tmp_path)
    monkeypatch.setattr(migrator, "_load_qa_fix_max_iterations", lambda default=3: 1)
    monkeypatch.setattr(migrator, "_library_guard_errors", lambda m, s: [])
    failed = (1, [{"id": "frontend-library", "status": "FAILED", "returncode": 1, "output": "[ERROR] GLOBAL_DOM_MUTATION src/A/A.tsx:3"}])
    monkeypatch.setattr(headless_engine, "run_stack_validators", lambda *a, **k: failed)
    monkeypatch.setattr(migrator, "_run_command", lambda *a, **k: 0)

    rc = migrator._run_qa_fix_loop(RunCommand("QA", ["__qa_fix_loop__"], "qa-fix-loop", "02-Test Module", "First Flow"))

    assert rc == 1
    rejections = (migrator._task_spec_dir("02-Test Module", "First Flow") / "gate-rejections.md").read_text(encoding="utf-8")
    assert "## Attempt 1" in rejections and "## Attempt 2" in rejections
    assert "### frontend-library" in rejections and "GLOBAL_DOM_MUTATION" in rejections


def test_gate_rejections_reach_validator_and_fix_contracts(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    migrator = HeadlessMigrator(tmp_path)

    validator = migrator._recipe_prompt(migrator.qa_agent, "02-Test Module", "First Flow")
    fix = migrator._recipe_prompt(migrator.fix_agent, "02-Test Module", "First Flow")

    assert "gate-rejections.md` exists" in validator and "## Specification conflicts" in validator
    assert "gate-rejections.md` exists" in fix and "never reintroduce" in fix
    assert "makes a listed gate fail again" in fix and "would make a listed gate fail again" in validator
    assert "external evidence absent from `input/**`" in validator and "PASSED_WITH_WARNINGS" in validator


def test_final_submodule_is_the_last_pending_one(tmp_path: Path, monkeypatch) -> None:
    write_docs(tmp_path)
    runtime = tmp_path / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    migrator = HeadlessMigrator(tmp_path)
    current = {"module": "02-M", "submodule": "A"}
    monkeypatch.setattr(migrator, "list_pending_submodules", lambda: [current, {"module": "02-M", "submodule": "B"}])
    assert not migrator._is_final_submodule("02-M", "A")
    monkeypatch.setattr(migrator, "list_pending_submodules", lambda: [current])
    assert migrator._is_final_submodule("02-M", "A")
    monkeypatch.setattr(migrator, "list_pending_submodules", lambda: [])
    assert migrator._is_final_submodule("02-M", "A")
