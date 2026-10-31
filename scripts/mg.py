#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml
from docker_workspace import DockerWorkspace
from env_config import load_project_env
from headless_engine import (
    AbortRecord,
    CloudPaths,
    HeadlessMigrator,
    MgError,
    ModuleRef,
    RunCommand,
    SubmoduleRef,
    TokenUsage,
    _effective_state_status,
    _extract_cost_field,
    _extract_int_field,
    _extract_json_token_usage,
    _extract_token_usage,
    _first_float,
    _first_int,
    _usage_from_candidate,
    _usage_from_dict,
    _usage_to_dict,
)
from providers import get_adapter
from runtime_launcher_config import LauncherRuntimeConfig
from terminal_summary import build_terminal_summary, write_terminal_summary
from workspace import MigrationPaths

DEFAULT_IMAGE = "sem:latest"
DOCKER_PASSTHROUGH_ENV = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
)
DEFAULT_LOG_RETENTION_DAYS = 30
DEFAULT_LOG_MAX_RUNS = 200

# Compatibility re-exports for callers that still import engine symbols from mg.
__all__ = [
    "AbortRecord",
    "CloudPaths",
    "HeadlessMigrator",
    "MgError",
    "ModuleRef",
    "RunCommand",
    "SubmoduleRef",
    "TokenUsage",
    "_effective_state_status",
    "_extract_cost_field",
    "_extract_int_field",
    "_extract_json_token_usage",
    "_extract_token_usage",
    "_first_float",
    "_first_int",
    "_usage_from_candidate",
    "_usage_from_dict",
    "_usage_to_dict",
]


def project_root_from_args(value: str = "") -> Path:
    if value:
        return Path(value).expanduser().resolve()
    env_root = os.environ.get("SEM_PROJECT_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parents[1]


def ensure_default_config(project_root: Path) -> Path:
    configured = os.environ.get("SEM_RUNTIME_CONFIG")
    if configured:
        return Path(configured).expanduser()
    mounted = Path("/config/runtime.yaml")
    if mounted.exists():
        os.environ["SEM_RUNTIME_CONFIG"] = str(mounted)
        return mounted
    return project_root / "orchestration" / "runtime.config.yaml"


def run_host_docker(argv: Sequence[str]) -> int:
    argv = _docker_command_args(argv)
    image = os.environ.get("MG_IMAGE", DEFAULT_IMAGE)
    user = os.environ.get("USER") or "sem"
    workspace = _host_workspace(user)
    config = _host_config(workspace)
    if _is_config_edit(argv):
        return _edit_host_config(config)
    workspace_hash = _workspace_hash(workspace)
    container_name = _docker_container_name(user, workspace_hash)
    try:
        contract = DockerWorkspace.from_host(workspace, config)
        if argv and argv[0] == "clean":
            contract.validate_clean_paths()
            current = _read_host_state(contract.state_root() / "current.json")
            if current.get("status") in ("running", "starting", "stopping"):
                print("mg: cannot clean while a migration is active; stop it first.", file=sys.stderr)
                return 1
        dashboard_cid = _matching_dashboard(contract)
    except (OSError, RuntimeError, ValueError, yaml.YAMLError) as exc:
        print(f"mg: {exc}", file=sys.stderr)
        return 1

    # Guard: refuse to start if a migration is already active or stopping.
    if argv and argv[0] == "start":
        try:
            current = _read_host_state(contract.state_root() / "current.json")
        except (OSError, ValueError, yaml.YAMLError) as exc:
            print(f"mg: cannot resolve migration state: {exc}", file=sys.stderr)
            return 1
        if current.get("status") in ("running", "starting", "stopping"):
            run_id = str(current.get("run_id") or "")
            status = str(current.get("status") or "")
            step = str(current.get("submodule_title") or current.get("submodule") or "")
            msg = f"mg: cannot start — a migration is already {status}"
            if run_id:
                msg += f" (run_id={run_id}"
                if step:
                    msg += f", step={step}"
                msg += ")"
            if status == "stopping":
                msg += ". Wait for it to finish or check `mg state`."
            else:
                msg += ". Stop it first with: mg stop"
            print(msg, file=sys.stderr)
            return 1

    if dashboard_cid:
        return _exec_in_dashboard(dashboard_cid, argv, user)
    if argv and argv[0] == "stop":
        try:
            return _stop_host_container(argv, workspace, user, workspace_hash, container_name)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            print(f"mg: cannot resolve migration state: {exc}", file=sys.stderr)
            return 1

    if not config.exists() or config.is_dir():
        print(f"mg: config file not found: {config}", file=sys.stderr)
        print("mg: create it from deployment/runtime.cloud.example.yaml.", file=sys.stderr)
        return 2
    is_clean = bool(argv and argv[0] == "clean")
    if not is_clean:
        for target, source in contract.mounts.items():
            if target not in ("/config/runtime.yaml", "/app/project.config.json"):
                source.mkdir(parents=True, exist_ok=True)
        _rotate_host_logs(workspace)
    command = [
        "docker", "run", "--rm",
        "--label", "com.sem.role=cli",
        "--label", f"com.sem.user={user}",
        "--label", f"com.sem.workspace_hash={workspace_hash}",
        "--label", f"com.sem.workspace={workspace}",
    ]
    for env_file in _host_env_files(workspace):
        command.extend(["--env-file", str(env_file)])
    # Host-exported values override env files, then the container path contract
    # overrides host SEM_* paths so they cannot redirect persistent writes.
    from env_config import read_project_env
    for name in set().union(*(read_project_env(path.parent) for path in _host_env_files(workspace))):
        if name in os.environ:
            command.extend(["-e", name])
    for name, value in contract.environment.items():
        command.extend(["-e", f"{name}={value}"])
    command.extend([
        "-e", f"SEM_DOCKER_CONTAINER_NAME={container_name if argv and argv[0] == 'start' else ''}",
        "-e", f"USER={user}",
    ])
    for target, source in contract.mounts.items():
        if target == "/app/project.config.json" and not source.is_file():
            continue
        if is_clean:
            # Unlike -v, --mount never creates absent host directories, including
            # on dry-run or a clean rejected by the in-container active guard.
            command.extend(["--mount", f"type=bind,source={source},target={target}"])
        else:
            command.extend(["-v", f"{source}:{target}"])
    for name in DOCKER_PASSTHROUGH_ENV:
        if os.environ.get(name):
            command.extend(["-e", name])

    if argv and argv[0] == "start":
        command.extend(["--name", container_name, "--label", "com.sem.command=start"])
    command.extend([image, "mg", *argv])
    return subprocess.call(command)


def _host_env_files(workspace: Path) -> List[Path]:
    roots = [Path(__file__).resolve().parents[1], workspace]
    return list(dict.fromkeys(root / name for root in roots for name in (".env", ".env.local") if (root / name).is_file()))


def _matching_dashboard(contract: DockerWorkspace) -> str:
    """Return a dashboard proven to mount this workspace, or raise if unverifiable."""
    result = subprocess.run(
        ["docker", "ps", "-q", "--filter", "label=com.docker.compose.service=mg", "--filter", "status=running"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError("cannot verify running dashboard containers: " + (result.stderr.strip() or "docker ps failed"))
    container_ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not container_ids:
        return ""
    inspected = subprocess.run(["docker", "inspect", *container_ids], capture_output=True, text=True)
    if inspected.returncode != 0:
        raise RuntimeError("cannot verify dashboard workspace mounts: " + (inspected.stderr.strip() or "docker inspect failed"))
    try:
        containers = json.loads(inspected.stdout)
        if not isinstance(containers, list):
            raise ValueError("inspect output is not a list")
        matches = []
        for container in containers:
            if _container_matches_workspace(container, contract):
                matches.append(str(container.get("Id") or ""))
        if len(matches) > 1:
            raise RuntimeError("multiple dashboard containers match this workspace; refusing ambiguous routing")
        if matches:
            return matches[0]
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        raise RuntimeError(f"cannot verify dashboard workspace mounts: {exc}") from exc
    return ""


def _container_matches_workspace(container: Mapping[str, Any], contract: DockerWorkspace, *, require_project: bool = True) -> bool:
    mounts = {
        str(item.get("Destination") or ""): Path(str(item.get("Source") or "")).resolve()
        for item in container.get("Mounts") or []
        if isinstance(item, dict) and item.get("Type") == "bind" and item.get("Source")
    }
    configured_env = dict(
        item.split("=", 1) for item in container.get("Config", {}).get("Env", [])
        if isinstance(item, str) and "=" in item
    )
    expected = dict(contract.mounts)
    if not require_project and not expected["/app/project.config.json"].is_file():
        expected.pop("/app/project.config.json")
    return all(mounts.get(target) == path for target, path in expected.items()) and all(
        name not in configured_env or configured_env[name] == value
        for name, value in contract.environment.items()
    )


def _exec_in_dashboard(container_id: str, argv: Sequence[str], user: str) -> int:
    """Run *argv* inside the already-running dashboard container via docker exec.

    The dashboard and CLI share the same workspace volumes, codegraph index,
    and state files — so the dashboard UI reflects CLI runs immediately.
    """
    command = [
        "docker", "exec",
        "-e", f"USER={user}",
        container_id, "mg", *argv,
    ]
    return subprocess.call(command)


def _host_workspace(user: str) -> Path:
    configured = os.environ.get("MG_WORKSPACE")
    if configured:
        return Path(configured).expanduser().resolve()
    # Same default as the compose workspace mounts.
    return Path(__file__).resolve().parents[1]


def _host_config(workspace: Path) -> Path:
    return Path(os.environ.get("MG_CONFIG") or workspace / "orchestration" / "runtime.config.yaml").expanduser().resolve()


def _host_state_root(workspace: Path) -> Path:
    """Return the host-visible state root, preserving the Docker contract."""
    return DockerWorkspace.from_host(workspace, _host_config(workspace)).state_root()


def _host_paths(workspace: Path) -> MigrationPaths:
    contract = DockerWorkspace.from_host(workspace, _host_config(workspace))
    output = contract.host_path(contract.runtime_paths()["output_root"])
    return MigrationPaths(workspace, {"paths": {"output_root": str(output)}})


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _rotate_host_logs(workspace: Path) -> None:
    retention_days = _int_env("MG_LOG_RETENTION_DAYS", DEFAULT_LOG_RETENTION_DAYS)
    max_runs = _int_env("MG_LOG_MAX_RUNS", DEFAULT_LOG_MAX_RUNS)
    current_run = str(_read_host_state(_host_state_root(workspace) / "current.json").get("run_id") or "")
    now = time.time()
    for runs_dir in [
        _host_paths(workspace).logs_root / "runs",
        workspace / "logs" / "runs",  # legacy location (before output/logs/); purged over time
    ]:
        if not runs_dir.exists():
            continue
        if retention_days >= 0:
            cutoff = now - retention_days * 86400
            for run_dir in _host_log_run_dirs(runs_dir):
                if run_dir.name == current_run:
                    continue
                try:
                    if run_dir.stat().st_mtime < cutoff:
                        shutil.rmtree(run_dir)
                except OSError:
                    continue
        if max_runs > 0:
            run_dirs = sorted(_host_log_run_dirs(runs_dir), key=lambda item: item.stat().st_mtime, reverse=True)
            for run_dir in run_dirs[max_runs:]:
                if run_dir.name == current_run:
                    continue
                try:
                    shutil.rmtree(run_dir)
                except OSError:
                    continue


def _host_log_run_dirs(runs_dir: Path) -> List[Path]:
    try:
        items = list(runs_dir.iterdir())
    except OSError:
        return []
    return [item for item in items if item.is_dir() and not item.is_symlink()]


def _load_yaml_file(path: Path) -> Dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return data if isinstance(data, dict) else {}


def _run_doctor_command(command: Sequence[str], timeout_seconds: int = 10) -> Tuple[int, str, str]:
    try:
        result = subprocess.run(list(command), capture_output=True, text=True, timeout=timeout_seconds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 124, "", str(exc)
    return result.returncode, result.stdout, result.stderr


def doctor_host(args: argparse.Namespace) -> int:
    user = os.environ.get("USER") or "sem"
    workspace = _host_workspace(user)
    config = _host_config(workspace)
    image = os.environ.get("MG_IMAGE", DEFAULT_IMAGE)
    checks: List[Tuple[str, str, str]] = []

    def add(status: str, name: str, detail: str = "") -> None:
        checks.append((status, name, detail))

    docker_path = shutil.which("docker")
    if docker_path:
        add("OK", "docker executable", docker_path)
        docker_rc, docker_stdout, docker_stderr = _run_doctor_command(["docker", "info"], timeout_seconds=10)
        if docker_rc == 0:
            add("OK", "docker daemon")
        else:
            add("FAIL", "docker daemon", (docker_stderr or docker_stdout).strip())
        image_rc, image_stdout, image_stderr = _run_doctor_command(["docker", "image", "inspect", image], timeout_seconds=10)
        if image_rc == 0:
            add("OK", "docker image", image)
            tool_rc, tool_stdout, tool_stderr = _run_doctor_command(["docker", "run", "--rm", "--entrypoint", "sh", image, "-c", "command -v copilot >/dev/null && command -v codegraph >/dev/null"], timeout_seconds=20)
            if tool_rc == 0:
                add("OK", "image tools", "copilot and codegraph available")
            else:
                add("FAIL", "image tools", (tool_stderr or tool_stdout).strip())
        else:
            add("FAIL", "docker image", (image_stderr or image_stdout).strip() or f"{image} not found; build or load it first")
    else:
        add("FAIL", "docker executable", "docker not found in PATH")

    add("OK" if workspace.exists() else "FAIL", "workspace", str(workspace))

    runtime: Dict[str, Any] = {}
    if config.is_file():
        try:
            runtime = _load_yaml_file(config)
            add("OK", "runtime config", str(config))
        except (OSError, yaml.YAMLError) as exc:
            add("FAIL", "runtime config", str(exc))
    else:
        add("FAIL", "runtime config", f"missing: {config}")

    # Docker Compose is the source of truth for source and graph routes.
    if docker_path:
        compose_file = Path(__file__).resolve().parents[1] / "deployment/docker-compose.yml"
        route_rc, route_stdout, route_stderr = _run_doctor_command(
            ["docker", "compose", "-f", str(compose_file), "config", "--format", "json"],
            timeout_seconds=15,
        )
        if route_rc:
            add("FAIL", "docker routes", (route_stderr or route_stdout).strip())
        else:
            try:
                service = json.loads(route_stdout)["services"]["mg"]
                route_env = service.get("environment") or {}
                mounts = service.get("volumes") or []
                for name, env_key in (
                    ("legacy code", "SEM_LEGACY_CODE_ROOT"),
                    ("generated code", "SEM_GENERATED_CODE_ROOT"),
                    ("legacy graph", "SEM_LEGACY_GRAPH_ROOT"),
                    ("target graph", "SEM_TARGET_GRAPH_ROOT"),
                ):
                    target = str(route_env.get(env_key) or "")
                    mount = next((item for item in mounts if isinstance(item, dict)
                                  and item.get("target") == target and item.get("type") == "bind"), None)
                    if target.startswith("/") and mount and mount.get("source"):
                        add("OK", f"docker route: {name}", f"{mount['source']} → {target}")
                    else:
                        add("FAIL", f"docker route: {name}", "container path is not an absolute bind target")
            except (ValueError, KeyError, TypeError) as exc:
                add("FAIL", "docker routes", f"invalid compose output: {exc}")

    launcher = runtime.get("launcher") if isinstance(runtime.get("launcher"), dict) else {}
    runtime_config = LauncherRuntimeConfig(raw=runtime)
    has_copilot_token = any(os.environ.get(name) for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"))
    add("OK" if has_copilot_token else "WARN", "GitHub Copilot token",
        "provided through environment" if has_copilot_token else "not in the environment; connect Copilot in the dashboard (Agents & Stack)")

    copilot_adapter = get_adapter("copilot")
    if copilot_adapter is None:
        add("FAIL", "copilot runner", "missing")
    else:
        problems = copilot_adapter.validate(runtime_config)
        add("FAIL" if problems else "OK", "copilot runner", "; ".join(problems) or "explicit model, non-interactive prompt")

    agents = launcher.get("agents") if isinstance(launcher.get("agents"), dict) else {}
    for agent_name, agent_cfg in agents.items():
        if not isinstance(agent_cfg, dict):
            add("FAIL", f"agent config: {agent_name}", "must be a mapping")
            continue
        if agent_cfg.get("instructions"):
            add("OK", f"agent instructions: {agent_name}", str(agent_cfg.get("instructions")))
        else:
            add("FAIL", f"agent instructions: {agent_name}", "missing instructions path")

    add("OK", "AI provider", "GitHub Copilot")
    logrotate_path = Path("/app/logrotate.sem")
    if logrotate_path.exists():
        add("OK", "logrotate config", str(logrotate_path))
    else:
        add("WARN", "logrotate config", "not installed; internal run-directory retention still applies")
    add("OK", "internal log retention", f"days={_int_env('MG_LOG_RETENTION_DAYS', DEFAULT_LOG_RETENTION_DAYS)} max_runs={_int_env('MG_LOG_MAX_RUNS', DEFAULT_LOG_MAX_RUNS)}")

    width = max(len(status) for status, _, _ in checks) if checks else 4
    for status, name, detail in checks:
        suffix = f" - {detail}" if detail else ""
        print(f"[{status:<{width}}] {name}{suffix}")
    failures = sum(1 for status, _, _ in checks if status == "FAIL")
    warnings = sum(1 for status, _, _ in checks if status == "WARN")
    print(f"\nSummary: {failures} failure(s), {warnings} warning(s), {len(checks)} check(s)")
    return 1 if failures else 0


def _docker_command_args(argv: Sequence[str]) -> List[str]:
    result: List[str] = []
    skip_next = False
    for item in argv:
        if skip_next:
            skip_next = False
            continue
        if item == "--docker":
            continue
        if item == "--project-root":
            skip_next = True
            continue
        if item.startswith("--project-root="):
            continue
        result.append(item)
    return result


def _is_config_edit(argv: Sequence[str]) -> bool:
    return list(argv[:2]) == ["config", "edit"] or list(argv[:1]) == ["config-edit"]


def _edit_host_config(config: Path) -> int:
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not editor:
        print("mg: set VISUAL or EDITOR before running `mg --docker config edit`.", file=sys.stderr)
        return 2
    config.parent.mkdir(parents=True, exist_ok=True)
    if config.is_dir():
        print(f"mg: config path is a directory, expected a YAML file: {config}", file=sys.stderr)
        print("mg: remove that directory and copy cli/runtime.cloud.example.yaml to this path.", file=sys.stderr)
        return 2
    if not config.exists():
        config.write_text("# shift88 runtime config\n", encoding="utf-8")
        config.chmod(0o600)
    return subprocess.call([editor, str(config)])


def _workspace_hash(workspace: Path) -> str:
    return hashlib.sha256(str(workspace).encode("utf-8")).hexdigest()[:12]


def _docker_container_name(user: str, workspace_hash: str) -> str:
    safe_user = re.sub(r"[^A-Za-z0-9_.-]+", "-", user).strip("-._") or "user"
    return f"sem-{safe_user}-{workspace_hash}"


def _stop_host_container(argv: Sequence[str], workspace: Path, user: str, workspace_hash: str, container_name: str) -> int:
    requested_run_id = _value_after(argv, "--run-id")
    state_file = _host_state_root(workspace) / "current.json"
    current_state = _read_host_state(state_file)
    if requested_run_id and current_state.get("run_id") and current_state.get("run_id") != requested_run_id:
        print(f"mg: current run does not match {requested_run_id}.", file=sys.stderr)
        return 1
    state_container = str(current_state.get("container_name") or "").strip()
    target = state_container or container_name
    result = subprocess.run([
        "docker", "ps", "-q",
        "--filter", f"name=^{target}$",
        "--filter", "label=com.sem.command=start",
        "--filter", f"label=com.sem.user={user}",
        "--filter", f"label=com.sem.workspace_hash={workspace_hash}",
    ], capture_output=True, text=True)
    if result.returncode != 0:
        print(result.stderr.strip() or "mg: failed to query Docker containers.", file=sys.stderr)
        return result.returncode
    container_ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not container_ids:
        if current_state.get("status") in ("running", "starting", "stopping"):
            print("mg: active state found but no matching migration container; cannot safely stop this run.", file=sys.stderr)
            return 1
        print("No active run found for this workspace.")
        return 0
    if len(container_ids) != 1:
        print("mg: multiple migration containers match this workspace; refusing ambiguous stop.", file=sys.stderr)
        return 1
    inspected = subprocess.run(["docker", "inspect", container_ids[0]], capture_output=True, text=True)
    try:
        containers = json.loads(inspected.stdout) if inspected.returncode == 0 else []
        contract = DockerWorkspace.from_host(workspace, _host_config(workspace))
        if len(containers) != 1 or not _container_matches_workspace(containers[0], contract, require_project=False):
            raise ValueError("migration container does not match configured workspace mounts/config")
    except (AttributeError, TypeError, ValueError) as exc:
        print(f"mg: cannot safely stop: {exc}", file=sys.stderr)
        return 1
    # Signal the agent's process group before stopping PID 1: older images may
    # not install a graceful SIGTERM handler in the migration engine.
    subprocess.run(["docker", "exec", container_ids[0], "mg", *argv], text=True)
    now = datetime.now(timezone.utc).isoformat()
    _write_host_state_patch(state_file, {"status": "stopping", "stop_requested": True, "updated_at": now})
    stop = subprocess.run(["docker", "stop", *container_ids], text=True)
    if stop.returncode == 0:
        finished = datetime.now(timezone.utc).isoformat()
        _write_host_state_patch(state_file, {"status": "stopped", "phase": "stopped", "stop_requested": True, "exit_code": 130, "finished_at": finished, "updated_at": finished})
        _write_host_terminal_summary(workspace, 130)
    return stop.returncode


def _write_host_terminal_summary(workspace: Path, rc: int) -> None:
    state = _read_host_state(_host_state_root(workspace) / "current.json")
    run_id = str(state.get("run_id") or "")
    if not run_id:
        return
    payload = build_terminal_summary(
        run_id,
        str(state.get("module") or ""),
        str(state.get("submodule") or state.get("submodule_title") or ""),
        rc,
        bool(state.get("stop_requested")),
        str(state.get("started_at") or ""),
        str(state.get("terminal_phase") or state.get("phase") or ""),
        workspace,
        _host_paths(workspace).run_log_dir(run_id) / "launcher.log",
    )
    write_terminal_summary(payload, workspace, _host_paths(workspace))


def _value_after(argv: Sequence[str], option: str) -> str:
    for index, item in enumerate(argv):
        if item == option and index + 1 < len(argv):
            return argv[index + 1]
        if item.startswith(option + "="):
            return item.split("=", 1)[1]
    return ""


def _read_host_state(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_host_state_patch(path: Path, patch: Mapping[str, Any]) -> None:
    state = _read_host_state(path)
    state.update(patch)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_world_readable(path, json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def _write_world_readable(path: Path, content: str) -> None:
    """Write *content* to *path* with mode 0o666, bypassing the process umask.

    State files must be writable by both the container (root) and the host CLI
    user. os.open mode is affected by umask, so we also call os.chmod after
    closing. The chmod only succeeds when the caller owns the file (root in the
    container, host user when creating a new file); the suppress is intentional
    for the case where the host user can *write* an existing file but not
    *chmod* it (container-owned with 0666 already set).
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o666)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o666)
    except PermissionError:
        pass


def _mg_dashboard_url() -> str:
    return str(os.environ.get("MG_DASHBOARD_URL") or "").rstrip("/") or "http://localhost:8080"




def cmd_login(_args: argparse.Namespace) -> int:
    import urllib.error
    import urllib.request

    base = _mg_dashboard_url()

    def _post(path: str, payload: dict) -> tuple[int, dict]:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{base}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read())
            except (OSError, ValueError):
                body = {}
            return exc.code, body

    print("shift88 — Login")
    email = input("Email: ").strip().lower()
    if not email:
        print("mg: email is required", file=sys.stderr)
        return 1

    print(f"Sending verification code to {email}...")
    status, body = _post("/api/auth/request-code", {"email": email})
    if status == 403:
        print("mg: email not authorized", file=sys.stderr)
        return 1
    if status == 429:
        retry = body.get("retry_after", "?")
        print(f"mg: rate limited — try again in {retry} seconds", file=sys.stderr)
        return 1
    if status != 200:
        detail = body.get("detail") or body.get("error") or "unknown error"
        print(f"mg: failed to send code: {detail}", file=sys.stderr)
        return 1

    expires = body.get("expires_in_seconds", 900) // 60
    print(f"Code sent. Enter the 6-digit code (expires in {expires} min):")
    code = input("Code: ").strip()
    if not code:
        print("mg: code is required", file=sys.stderr)
        return 1

    status, body = _post("/api/auth/verify-code", {"email": email, "code": code, "session_hours": 2})
    if status == 401:
        err = body.get("error", "")
        if err == "expired_code":
            print("mg: code has expired — run 'mg login' again", file=sys.stderr)
        else:
            print("mg: invalid code", file=sys.stderr)
        return 1
    if status == 429:
        print("mg: too many attempts — run 'mg login' again", file=sys.stderr)
        return 1
    if status != 200:
        detail = body.get("detail") or body.get("error") or "unknown error"
        print(f"mg: verification failed: {detail}", file=sys.stderr)
        return 1

    token = body.get("token", "")
    expires_epoch = float(body.get("expires_at_epoch") or 0)
    if not token:
        print("mg: server returned no token", file=sys.stderr)
        return 1

    import mg_auth
    mg_auth.save_token(email, token, expires_epoch)
    print(f"Authenticated as {email}. Session valid for 2 hours.")
    return 0


def cmd_logout(_args: argparse.Namespace) -> int:
    import mg_auth
    email = mg_auth.current_email()
    mg_auth.clear_token()
    if email:
        print(f"Logged out ({email}).")
    else:
        print("Already logged out.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mg", description="MigraT AI cloud/headless CLI")
    parser.add_argument("--project-root", default="", help="Project root for direct/headless execution")
    parser.add_argument("--docker", action="store_true", help=argparse.SUPPRESS)  # kept for compatibility: Docker is always used
    subparsers = parser.add_subparsers(dest="command")

    config = subparsers.add_parser("config")
    config_sub = config.add_subparsers(dest="config_command")
    config_sub.add_parser("edit")
    config_edit = subparsers.add_parser("config-edit")
    config_edit.set_defaults(command="config_edit")

    modules = subparsers.add_parser("modules")
    modules.add_argument("--json", action="store_true", dest="as_json")

    ps = subparsers.add_parser("ps")
    ps_sub = ps.add_subparsers(dest="ps_command")
    ps_sub.add_parser("modules")

    start = subparsers.add_parser("start")
    start.add_argument("--module", "-m", default="")
    start.add_argument("--module-code", "-md", default="", help="Alias for --module")
    start.add_argument("--submodule", "-s", default="")
    start.add_argument("--submodule-code", "-sd", default="", help="Alias for --submodule")
    start.add_argument("--no-auto-continue", action="store_true")
    stop = subparsers.add_parser("stop")
    stop.add_argument("--run-id", default="")

    unlock = subparsers.add_parser("unlock", help="Inspect or explicitly recover an abandoned workspace lock")
    unlock.add_argument("--token", default="")
    unlock.add_argument("--force", action="store_true")

    state = subparsers.add_parser("state")
    state.add_argument("--run-id", default="")

    logs = subparsers.add_parser("logs")
    logs.add_argument("--run-id", default="")
    logs.add_argument("--tail", type=int, default=80)
    logs.add_argument("--live", action="store_true", help="Show live migration log from output/logs/")
    logs.add_argument("--rotate", action="store_true", help="Run logrotate explicitly and exit")

    aborts = subparsers.add_parser("aborts")
    aborts.add_argument("--json", action="store_true", dest="as_json")
    aborts.add_argument("--reopenable", action="store_true", help="Show only aborts that still need revalidation")

    reopen_abort = subparsers.add_parser("reopen-abort")
    reopen_abort.add_argument("--module", "-m", default="")
    reopen_abort.add_argument("--submodule", "-s", default="")
    reopen_abort.add_argument("--scope", choices=("qa", "implement", "all"), default="qa")
    reopen_abort.add_argument("--all", action="store_true", dest="all_records")

    spend = subparsers.add_parser("spend")
    spend.add_argument("--json", action="store_true", dest="as_json")

    subparsers.add_parser("doctor")

    codegraph = subparsers.add_parser("codegraph")
    cg_sub = codegraph.add_subparsers(dest="codegraph_command")
    cg_sub.add_parser("sync")

    project = subparsers.add_parser("project", help="Show or edit project name/slug and output repository")
    project_sub = project.add_subparsers(dest="project_command")
    project_show = project_sub.add_parser("show")
    project_show.add_argument("--json", action="store_true", dest="as_json")
    project_set = project_sub.add_parser("set")
    project_set.add_argument("--name", default=None, help="project.name in project.config.json")
    project_set.add_argument("--slug", default=None, help="project.slug in project.config.json")
    project_set.add_argument("--repository", default=None, help="output.git.repository (SSH URL) in runtime config")
    project_set.add_argument("--active-app", default=None, dest="active_app", help="target_stack.active_app in project.config.json (empty string to clear)")

    clean = subparsers.add_parser("clean", help="Clean generated migration data (CLI only)")
    clean_mode = clean.add_mutually_exclusive_group()
    clean_mode.add_argument(
        "--generated-only", dest="mode", action="store_const", const="generated-only",
        help="Remove generated output and reset preflight state; keep input and CodeGraph projects (default)",
    )
    clean_mode.add_argument(
        "--output-only", dest="mode", action="store_const", const="output-only",
        help="Remove all output, runtime state and generated pre-migration files; keep CodeGraph projects",
    )
    clean_mode.add_argument(
        "--full", dest="mode", action="store_const", const="full",
        help="Everything in --output-only plus obsolete source wrappers, unused validators/workflows and unwired CI files",
    )
    clean.set_defaults(mode="generated-only")
    clean.add_argument("--dry-run", action="store_true", help="Show what would be removed without removing anything")
    clean.add_argument("--keep-token-usage", action="store_true", help="Preserve token cost files (only with --generated-only)")

    subparsers.add_parser("login", help="Authenticate with the shift88 dashboard")
    subparsers.add_parser("logout", help="Clear stored authentication token")

    return parser


def _check_cli_auth() -> int:
    """Return non-zero and print error if CLI auth is required but not satisfied.

    Auth is only enforced on the *host* CLI. Inside the container
    (SEM_IN_CONTAINER=1) the command always runs directly, so MG_AUTH_ENABLED
    from the env-file must not block execution.
    """
    if os.environ.get("SEM_IN_CONTAINER"):
        return 0
    if os.environ.get("MG_AUTH_ENABLED", "0") != "1":
        return 0
    import mg_auth
    if not mg_auth.is_authenticated():
        print("mg: not authenticated — run: mg login", file=sys.stderr)
        return 1
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    if os.environ.get("SEM_IN_CONTAINER"):
        # `docker exec` starts as root: use the user the entrypoint chose.
        from container_user import follow_recorded_user
        follow_recorded_user()
    command_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(command_argv)

    # login/logout always run locally, never through Docker
    if args.command == "login":
        return cmd_login(args)
    if args.command == "logout":
        return cmd_logout(args)

    # Load .env so MG_AUTH_ENABLED and other vars are visible on the host CLI,
    # even when the user hasn't exported them to their shell session.
    # .env.local takes precedence over .env (real credentials vs example).
    if not os.environ.get("SEM_IN_CONTAINER"):
        load_project_env(_host_workspace(os.environ.get("USER") or "sem"))
        load_project_env(Path(__file__).resolve().parents[1])

    # Auth check runs before any Docker routing so that mg logout actually
    # blocks subsequent commands on the host.
    rc = _check_cli_auth()
    if rc != 0:
        return rc

    if args.command == "doctor" and not os.environ.get("SEM_IN_CONTAINER"):
        return doctor_host(args)
    if not os.environ.get("SEM_IN_CONTAINER"):
        return run_host_docker(command_argv)
    project_root = project_root_from_args(args.project_root)
    try:
        ensure_default_config(project_root)
        if args.command == "clean":
            from clean_project import run_clean
            return run_clean(
                project_root,
                mode=args.mode,
                dry_run=args.dry_run,
                keep_token_usage=args.keep_token_usage,
            )
        migrator = HeadlessMigrator(project_root)
        if args.command == "unlock":
            return _unlock_workspace(migrator, args.token, args.force)
        if args.command == "config":
            if getattr(args, "config_command", "") == "edit":
                return migrator.edit_config()
            return migrator.show_config()
        if args.command == "config_edit":
            return migrator.edit_config()
        if args.command == "modules" or (args.command == "ps" and args.ps_command == "modules"):
            if getattr(args, "as_json", False):
                print(json.dumps(migrator.modules_data(), indent=2, ensure_ascii=False))
                return 0
            return migrator.print_modules()
        if args.command == "start":
            module = args.module or args.module_code
            submodule = args.submodule or args.submodule_code
            return migrator.start(module, submodule, auto_continue=not args.no_auto_continue)
        if args.command == "stop":
            return migrator.stop(args.run_id)
        if args.command == "state":
            return migrator.state(args.run_id)
        if args.command == "logs":
            return migrator.logs(args.run_id, args.tail, live=getattr(args, "live", False), rotate=getattr(args, "rotate", False))
        if args.command == "aborts":
            return migrator.aborts(getattr(args, "as_json", False), only_reopenable=getattr(args, "reopenable", False))
        if args.command == "reopen-abort":
            return migrator.reopen_abort(args.module, args.submodule, args.scope, getattr(args, "all_records", False))
        if args.command == "spend":
            return migrator.spend(getattr(args, "as_json", False))
        if args.command == "doctor":
            return migrator.show_config()
        if args.command == "codegraph" and args.codegraph_command == "sync":
            return migrator.codegraph_sync()
        if args.command == "project":
            if getattr(args, "project_command", "") == "set":
                return migrator.project_set(args.name, args.slug, args.repository,
                                            getattr(args, "active_app", None))
            return migrator.project_show(getattr(args, "as_json", False))
    except MgError as exc:
        print(f"mg: {exc}", file=sys.stderr)
        return exc.exit_code
    except (FileNotFoundError, IsADirectoryError, yaml.YAMLError) as exc:
        print(f"mg: {exc}", file=sys.stderr)
        return 2
    build_parser().print_help()
    return 2


def _unlock_workspace(migrator: HeadlessMigrator, token: str, force: bool) -> int:
    from workspace_lock import (
        WorkspaceLockError,
        describe_workspace_lock_owner,
        read_workspace_lock,
        recover_abandoned_workspace_lock,
        workspace_lock_path,
    )

    root = migrator.paths.pre_migration_root
    if not token:
        try:
            owner = read_workspace_lock(root)
        except WorkspaceLockError as exc:
            print(f"mg: {exc}", file=sys.stderr)
            return 1
        if owner is None:
            print("No workspace lock.")
            return 0
        print(f"{workspace_lock_path(root)}: {describe_workspace_lock_owner(owner)}")
        print("Recover an abandoned lock with: mg unlock --token TOKEN [--force]")
        return 1
    try:
        recovered = recover_abandoned_workspace_lock(root, token, force=force)
    except WorkspaceLockError as exc:
        print(f"mg: {exc}", file=sys.stderr)
        return 1
    current = migrator._read_json(migrator.current_state_path)
    run_id = str(recovered.get("run_id") or "")
    if isinstance(current, dict) and run_id and current.get("run_id") == run_id and current.get("status") in ("running", "starting", "stopping"):
        migrator._write_status_patch({
            "status": "stale", "phase": "stale", "updated_at": datetime.now(timezone.utc).isoformat(),
            "recovery_reason": "Explicit abandoned workspace lock recovery",
        })
        migrator._append_event(
            "workspace_lock_recovered", "Explicit abandoned lock recovery", "",
            str(current.get("module") or ""), str(current.get("submodule") or ""),
            run_id=run_id, lock_token=token,
        )
    print(f"Recovered workspace lock: {describe_workspace_lock_owner(recovered)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
