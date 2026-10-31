from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping

import config_store
import yaml
from agent_config import AgentConfig
from env_config import load_project_env
from providers import get_adapters


@dataclass(frozen=True)
class RunnerConfig:
    name: str
    command: List[str] = field(default_factory=list)
    default_model: str = ""
    available_models: List[str] = field(default_factory=list)
    model_aliases: Dict[str, str] = field(default_factory=dict)
    model_env_var: str = ""


@dataclass(frozen=True)
class OutputGitConfig:
    """Destination Git repository configuration (runtime.config.yaml -> output.git).

    Private SSH keys are never stored here; credentials come from the execution
    environment / SSH agent.
    """
    enabled: bool = False
    repository: str = ""
    branch: str = ""
    push: bool = True
    on_existing_branch: str = "reuse"


@dataclass(frozen=True)
class LauncherRuntimeConfig:
    default_model: str = ""
    agents: Dict[str, AgentConfig] = field(default_factory=dict)
    runners: Dict[str, RunnerConfig] = field(default_factory=dict)
    adapters: Dict[str, Any] = field(default_factory=dict)
    workflow_agents: Dict[str, Any] = field(default_factory=dict)
    environment: Dict[str, str] = field(default_factory=dict)
    output_git: OutputGitConfig = field(default_factory=OutputGitConfig)
    raw: Dict[str, Any] = field(default_factory=dict)


def runtime_config_path(project_root: Path) -> Path:
    """Resolve the active runtime YAML path (``SEM_RUNTIME_CONFIG`` or default).

    Args:
        project_root: Project root directory.

    Returns:
        Absolute path of the runtime config file (it may not exist).
    """
    load_project_env(project_root)
    configured_path = os.environ.get("SEM_RUNTIME_CONFIG", "").strip()
    runtime_path = Path(configured_path).expanduser() if configured_path else project_root / "orchestration" / "runtime.config.yaml"
    if not runtime_path.is_absolute():
        runtime_path = project_root / runtime_path
    return runtime_path


def load_runtime_yaml(project_root: Path) -> Dict[str, Any]:
    runtime_path = runtime_config_path(project_root)
    if runtime_path.is_dir():
        raise IsADirectoryError(f"Runtime config path is a directory, expected a YAML file: {runtime_path}")
    if not runtime_path.exists():
        raise FileNotFoundError(f"Runtime config file not found: {runtime_path}")
    with runtime_path.open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    return config_store.apply_runtime_overlay(Path(project_root), raw) if isinstance(raw, dict) else raw


def load_launcher_runtime_config(project_root: Path) -> LauncherRuntimeConfig:
    raw = load_runtime_yaml(project_root)
    launcher = raw.get("launcher") or {}
    adapters = get_adapters()
    runners = _load_runners(launcher.get("runners") or {}, adapters)
    agents = _load_agents(launcher.get("agents") or {}, runners)
    environment = _load_environment(launcher.get("environment") or {}, adapters)
    return LauncherRuntimeConfig(
        default_model=str(launcher.get("default_model") or ""),
        agents=agents,
        runners=runners,
        adapters=adapters,
        workflow_agents=dict(launcher.get("workflow_agents") or {}),
        environment=environment,
        output_git=_load_output_git(raw),
        raw=raw,
    )


def _load_output_git(raw: Mapping[str, Any]) -> OutputGitConfig:
    output_raw = raw.get("output")
    output: Dict[str, Any] = output_raw if isinstance(output_raw, dict) else {}
    git_raw = output.get("git")
    git: Dict[str, Any] = git_raw if isinstance(git_raw, dict) else {}
    on_existing = str(git.get("on_existing_branch") or "reuse").strip().lower()
    if on_existing not in {"reuse", "fail"}:
        on_existing = "reuse"
    return OutputGitConfig(
        enabled=bool(git.get("enabled", False)),
        repository=str(git.get("repository") or "").strip(),
        branch=str(git.get("branch") or "").strip(),
        push=bool(git.get("push", True)),
        on_existing_branch=on_existing,
    )


def _as_string_list(value: Any, fallback: List[str]) -> List[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()] or fallback
    if isinstance(value, tuple):
        return [str(item) for item in value if str(item).strip()] or fallback
    if isinstance(value, str):
        parts = [part for part in re.split(r"[\s,]+", value.strip()) if part]
        return parts or fallback
    return fallback


def _load_environment(config: Mapping[str, Any], adapters: Mapping[str, Any]) -> Dict[str, str]:
    """Merge adapter-provided environment defaults with launcher.environment (YAML wins)."""
    merged: Dict[str, str] = {}
    for adapter in adapters.values():
        for key, value in getattr(adapter, "environment", {}).items():
            merged.setdefault(str(key), str(value))
    for key, value in config.items():
        if value is not None:
            merged[str(key)] = str(value)
    return merged


def _adapter_to_runner(adapter: Any) -> RunnerConfig:
    return RunnerConfig(
        name=str(adapter.name),
        command=[str(item) for item in (adapter.command or [])],
        default_model=str(adapter.default_model or ""),
        available_models=[str(item) for item in (adapter.available_models() or [])],
        model_aliases={str(k): str(v) for k, v in (adapter.model_aliases() or {}).items()},
        model_env_var=str(adapter.model_env_var or ""),
    )


def _load_runners(config: Mapping[str, Any], adapters: Mapping[str, Any]) -> Dict[str, RunnerConfig]:
    runners: Dict[str, RunnerConfig] = {}
    for name, adapter in adapters.items():
        runners[str(name)] = _adapter_to_runner(adapter)
    for name, value in config.items():
        data = value if isinstance(value, dict) else {}
        base = runners.get(str(name))
        command = [str(item) for item in data.get("command") or []] or (
            list(base.command) if base else []
        )
        default_model = str(data.get("default_model") or (base.default_model if base else ""))
        available_models = _as_string_list(
            data.get("available_models"),
            list(base.available_models) if base else [],
        )
        aliases_raw = data.get("model_aliases")
        model_aliases = dict(base.model_aliases) if base else {}
        if isinstance(aliases_raw, dict) and aliases_raw:
            model_aliases.update({str(k): str(v) for k, v in aliases_raw.items()})
        model_env_var = str(data.get("model_env_var") or (base.model_env_var if base else ""))
        runners[str(name)] = RunnerConfig(
            name=str(name),
            command=command,
            default_model=default_model,
            available_models=available_models,
            model_aliases=model_aliases,
            model_env_var=model_env_var,
        )
    return runners


def _load_agents(config: Mapping[str, Any], runners: Mapping[str, RunnerConfig]) -> Dict[str, AgentConfig]:
    agents: Dict[str, AgentConfig] = {}
    for name, value in config.items():
        data = value or {}
        runner = str(data.get("runner") or "")
        # No implicit model: it must come from the provider catalogue (dashboard selection).
        model = str(data.get("model") or "")
        available_runners = _as_string_list(data.get("available_runners"), [runner])
        available_models = _as_string_list(data.get("available_models"), _models_for(available_runners, runners, model))
        agents[str(name)] = AgentConfig(
            name=str(name),
            runner=runner,
            model=model,
            provider=str(data.get("provider") or "").strip().lower(),
            label=str(data.get("label") or name),
            tone=str(data.get("tone") or "Default"),
            recipe=str(data.get("recipe") or f"orchestration/recipes/{name}.yaml"),
            instructions=str(data.get("instructions") or data.get("rules") or f"orchestration/agents/{name}.md"),
            available_runners=available_runners,
            available_models=available_models,
        )
    return agents


def _models_for(runner_names: List[str], runners: Mapping[str, RunnerConfig], fallback: str) -> List[str]:
    models: List[str] = []
    for runner_name in runner_names:
        runner = runners.get(runner_name)
        if not runner:
            continue
        for model in runner.available_models:
            if model not in models:
                models.append(model)
    return models or ([fallback] if fallback else [])


def resolve_runtime_value(value: str, runtime: LauncherRuntimeConfig) -> str:
    """Resolve ${section.key} placeholders and ${ENV_VAR} references recursively."""
    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if "." in key:
            current: Any = runtime.raw
            for part in key.split("."):
                if not isinstance(current, dict):
                    return ""
                current = current.get(part)
            return "" if current is None else str(current)
        return os.environ.get(key, "")

    resolved = str(value or "")
    for _ in range(8):
        next_value = re.sub(r"\$\{([^}]+)\}", replace, resolved)
        if next_value == resolved:
            break
        resolved = next_value
    if re.search(r"\$\{[^}]+\}", resolved):
        return ""
    return "" if re.search(r"<[^>]+>", resolved) else resolved


def render_command_template(command: List[str], values: Mapping[str, str]) -> List[str]:
    rendered: List[str] = []
    for token in command:
        value = token
        for key, replacement in values.items():
            value = value.replace("{{ " + key + " }}", replacement)
            value = value.replace("{{" + key + "}}", replacement)
        if value:
            rendered.append(value)
    return rendered
