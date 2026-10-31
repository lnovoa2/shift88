"""
agent_step.py - Runs ONE agent prompt through the configured runner.

Shared by the code-analysis steps and the stack builder. It does not own any
model configuration: runner, provider and model are the analyst's selection
(project.config.json > runtime YAML), validated with llm_settings exactly like
the module-ordering step. Nothing here knows about migrations.
"""
from __future__ import annotations

import codecs
import os
import select
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from error_groups import BEST_EFFORT
from module_order_runner import (
    _build_argv,
    _resolve_model,
    resolve_analyst_provider,
    resolve_analyst_runner_model,
)

LogFn = Callable[[str], None]

# The agent whose provider/model every product-level (non-migration) step inherits.
SELECTION_AGENT = "analyst"


@dataclass
class StepResult:
    ok: bool
    errors: List[str] = field(default_factory=list)
    exit_code: int = 0
    cancelled: bool = False


@dataclass
class AgentSelection:
    runner: str
    provider: str
    model: str
    resolved_model: str
    runner_config: Dict[str, Any]
    errors: List[str] = field(default_factory=list)


def resolve_selection(
    project_root: Path, fetch_missing: bool = True, agent_name: str = "analyst",
) -> AgentSelection:
    """Configured runner/provider/model for a product agent; migration defaults to analyst."""
    import llm_settings

    if agent_name == "analyst":
        runner, model, runners = resolve_analyst_runner_model(project_root)
        provider = resolve_analyst_provider(project_root, runner)
        errors: List[str] = []
    else:
        from module_order_runner import _project_config
        from runtime_launcher_config import load_launcher_runtime_config

        runtime = load_launcher_runtime_config(project_root)
        config = runtime.agents.get(agent_name)
        errors = [] if config else [f"Agent '{agent_name}' is not configured in runtime.config.yaml."]
        settings = _project_config(project_root).get("agents") or {}
        providers = settings.get("providers") or {}
        runner_overrides = settings.get("runners") or {}
        model_overrides = settings.get("models") or {}
        runner = str(runner_overrides.get(agent_name) or (config.runner if config else "copilot"))
        provider = llm_settings.normalize_provider(providers.get(agent_name) or (config.provider if config else ""))
        derived = {value: key for key, value in llm_settings.RUNNER_DEFAULT_PROVIDER.items()}.get(provider)
        if derived and derived in runtime.runners:
            runner = derived
        if runner not in runtime.runners:
            errors.append(f"Runner '{runner}' is not configured in runtime.config.yaml.")
        provider = provider or llm_settings.default_provider_for(runner)
        model = str(model_overrides.get(agent_name) or (config.model if config else ""))
        runners = {name: vars(value) for name, value in runtime.runners.items()}
    raw = runners.get(runner)
    runner_dict: Dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}
    resolved = _resolve_model(runner_dict, model) if runner_dict else model
    if not runner_dict:
        if not errors:
            errors.append(f"Runner '{runner}' is not configured in runtime.config.yaml.")
    elif not errors:
        errors.extend(llm_settings.provider_errors(project_root, provider))
        if not errors:
            problem = llm_settings.model_error(project_root, provider, resolved, fetch_missing=fetch_missing)
            if problem:
                errors.append(f"{agent_name.replace('_', ' ').title()}: {problem}")
    return AgentSelection(runner, provider, model, resolved, runner_dict, errors)


def _runner_env(project_root: Path, selection: AgentSelection) -> Dict[str, str]:
    import llm_settings
    from runtime_launcher_config import load_launcher_runtime_config, resolve_runtime_value

    env = os.environ.copy()
    runtime = load_launcher_runtime_config(project_root)
    for key, value in (runtime.environment or {}).items():
        resolved = resolve_runtime_value(str(value), runtime)
        if resolved:
            env[key] = resolved
    llm_settings.apply_overlay(env, llm_settings.runner_env(
        project_root, selection.runner, selection.provider, selection.resolved_model))
    return env


def run_agent_prompt(
    project_root: Path,
    prompt: str,
    cwd: Path,
    selection: AgentSelection,
    log: Optional[LogFn] = None,
    stop_event: Optional[threading.Event] = None,
    timeout: Optional[float] = None,
    done_check: Optional[Callable[[], bool]] = None,
) -> StepResult:
    """Run one prompt; stream raw output to ``log``.

    ``done_check`` lets a caller stop a runner that already produced its output
    but has not exited (same behaviour as the ordering step).
    """
    emit = log or (lambda _m: None)
    if selection.errors:
        return StepResult(False, list(selection.errors))
    argv = _build_argv(selection.runner_config, selection.resolved_model, prompt, project_root)
    if not argv:
        return StepResult(False, ["Runner command is empty. Check runtime.config.yaml."])
    try:
        env = _runner_env(project_root, selection)
    except BEST_EFFORT as exc:  # noqa: BLE001 - surfaced to the user as a step error
        return StepResult(False, [f"Cannot resolve runner environment: {exc}"])
    try:
        proc = subprocess.Popen(
            argv, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=False, bufsize=0, env=env,
        )
    except OSError as exc:
        return StepResult(False, [f"Cannot start runner: {exc}"], exit_code=-1)

    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    assert proc.stdout is not None
    started = time.time()
    done_since: Optional[float] = None

    def _stop() -> None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    while True:
        if stop_event is not None and stop_event.is_set():
            _stop()
            return StepResult(False, ["Cancelled by user."], exit_code=130, cancelled=True)
        if timeout and time.time() - started > timeout:
            _stop()
            return StepResult(False, [f"Runner timed out after {int(timeout)}s."], exit_code=124)
        if proc.poll() is not None:
            rest = proc.stdout.read()
            if rest:
                emit(decoder.decode(rest))
            break
        ready, _, _ = select.select([proc.stdout], [], [], 1.0)
        if ready:
            raw = proc.stdout.read(4096)
            if raw:
                text = decoder.decode(raw)
                if text:
                    emit(text)
        if done_check is not None and done_check():
            now = time.time()
            if done_since is None:
                done_since = now
            elif now - done_since >= 2.0:
                _stop()
                return StepResult(True, exit_code=0)
    code = proc.returncode or 0
    if code != 0 and done_check is not None and done_check():
        return StepResult(True, exit_code=code)
    if code != 0:
        return StepResult(False, [f"Runner exited with code {code}."], exit_code=code)
    return StepResult(True, exit_code=0)
