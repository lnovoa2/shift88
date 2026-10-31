"""
module_order_runner.py — Runs the LLM-based module ordering step.

Reads input/documentation/, builds a prompt from module-ordering-policy.yaml,
executes the configured preparation runner, and validates the output file
pre-migration/documentation-index/migration-order.json.
"""
from __future__ import annotations

import json
import os
import re
import select
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import config_store
from error_groups import BEST_EFFORT


def _project_config(project_root: Path) -> Dict[str, Any]:
    cfg = json.loads((project_root / "project.config.json").read_text(encoding="utf-8"))
    return config_store.load_project_config(project_root, cfg if isinstance(cfg, dict) else {})


LogFn = Callable[[str], None]


@dataclass
class OrderingResult:
    success: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    output_path: Optional[Path] = None
    exit_code: int = 0


def resolve_analyst_runner_model(project_root: Path) -> tuple:
    """Return (runner_name, model_name, runners_dict) for the analyst agent.

    Resolution order:
      1. project.config.json → agents.runners.analyst / agents.models.analyst
      2. runtime.config.yaml → launcher.agents.analyst.runner / model
      3. Runner fallback "copilot"; no model fallback (models come from the provider)
    """
    runner_name = "copilot"
    model_name = ""
    runners: Dict[str, Any] = {}

    try:
        from runtime_launcher_config import load_launcher_runtime_config
        runtime = load_launcher_runtime_config(project_root)
        if hasattr(runtime, "runners") and isinstance(runtime.runners, dict):
            runners = {
                k: (vars(v) if not isinstance(v, dict) and hasattr(v, "__dict__") else v)
                for k, v in runtime.runners.items()
            }
        # Default from runtime analyst agent config
        agents_cfg = runtime.raw.get("launcher", {}).get("agents", {}) if hasattr(runtime, "raw") else {}
        analyst_cfg = agents_cfg.get("analyst", {}) if isinstance(agents_cfg, dict) else {}
        if analyst_cfg.get("runner") and analyst_cfg["runner"] in runners:
            runner_name = str(analyst_cfg["runner"])
        if analyst_cfg.get("model"):
            model_name = str(analyst_cfg["model"])
    except BEST_EFFORT:  # noqa: BLE001
        pass

    # project.config.json overrides (highest priority)
    try:
        cfg = _project_config(project_root)
        agents = cfg.get("agents", {})
        pr = (agents.get("runners") or {}).get("analyst", "").strip()
        pm = (agents.get("models") or {}).get("analyst", "").strip()
        if pr and pr in runners:
            runner_name = pr
        if pm:
            model_name = pm
    except BEST_EFFORT:  # noqa: BLE001
        pass

    return runner_name, model_name, runners


def resolve_analyst_provider(project_root: Path, runner_name: str) -> str:
    """AI provider of the analyst: project.config.json > runtime YAML > the runner's natural provider."""
    import llm_settings

    try:
        cfg = _project_config(project_root)
        chosen = llm_settings.normalize_provider(((cfg.get("agents") or {}).get("providers") or {}).get("analyst"))
        if chosen:
            return chosen
    except (OSError, ValueError, AttributeError):
        pass
    try:
        from runtime_launcher_config import load_launcher_runtime_config

        analyst = load_launcher_runtime_config(project_root).agents.get("analyst")
        chosen = llm_settings.normalize_provider(analyst.provider if analyst else "")
        if chosen:
            return chosen
    except BEST_EFFORT:  # noqa: BLE001
        pass
    return llm_settings.default_provider_for(runner_name)


def _load_skill_prompt(project_root: Path) -> str:
    skill = project_root / "orchestration" / "skills" / "module-ordering-policy.yaml"
    if not skill.is_file():
        return ""
    try:
        import re
        text = skill.read_text(encoding="utf-8")
        m = re.search(r"^prompt:\s*\|(.+?)^(?=\S|\Z)", text, re.S | re.M)
        if m:
            raw = m.group(1)
            lines = raw.splitlines()
            if lines:
                indent = len(lines[0]) - len(lines[0].lstrip())
                return "\n".join(line[indent:] if len(line) > indent else line for line in lines).strip()
        return text
    except OSError:
        return ""


def _header_field(text: str, field: str) -> str:
    """Extract the value of ``- **Field**: value`` from a doc header block."""
    match = re.search(r"-\s*\*\*" + re.escape(field) + r"\*\*\s*:\s*(.+)", text)
    return match.group(1).strip() if match else ""


def _build_documentation_digest(project_root: Path) -> str:
    """Build a compact, bounded digest of the legacy documentation.

    Instead of shipping every .md in full (1.8 MB is too large for one prompt),
    this extracts the signal that matters for ordering — module/submodule title,
    purpose, actors/consumers and the documentation's own tier — from the header
    of each submodule. The LLM reasons over this digest together with the on-disk
    names instead of inferring only from names.
    """
    docs_dir = project_root / "input" / "documentation"
    if not docs_dir.is_dir():
        return ""
    lines: List[str] = []
    index_file = docs_dir / "01-modulos-plataforma.md"
    if index_file.is_file():
        lines.append(f"# INDEX FILE: {index_file.name} (module overview index, no code)")
    for module_dir in sorted(docs_dir.iterdir(), key=lambda p: p.name):
        if not module_dir.is_dir() or module_dir.name.startswith("."):
            continue
        lines.append(f"# MODULE: {module_dir.name}")
        for md in sorted(module_dir.glob("*.md"), key=lambda p: p.name):
            if md.stem == module_dir.name:
                continue  # module-overview index .md (not a submodule)
            if md.stem.endswith("-submodulos-json-extracted") or md.stem.endswith("-json-extracted"):
                continue
            try:
                head = md.read_text(encoding="utf-8", errors="replace")[:6000]
            except OSError:
                continue
            title_match = re.search(r"^#\s*(.+)$", head, re.M)
            title = title_match.group(1).strip() if title_match else md.stem
            purpose = _header_field(head, "Propósito") or _header_field(head, "Purpose")
            actors = _header_field(head, "Usuarios/Actores") or _header_field(head, "Users/actors")
            tier_match = re.search(r"\*\*Tier\*\*\s*:\s*([^\s|]+)", head)
            tier = tier_match.group(1) if tier_match else ""
            if not purpose and not actors and not tier_match:
                lines.append(f"- SUBMODULE: {title}")
                continue
            lines.append(f"- SUBMODULE: {title}")
            if tier:
                lines.append(f"  tier: {tier}")
            if purpose:
                lines.append(f"  purpose: {purpose[:500]}")
            if actors:
                lines.append(f"  actors: {actors[:300]}")
    return "\n".join(lines)


def _resolve_model(runner_config: Dict[str, Any], model_name: str) -> str:
    aliases = runner_config.get("model_aliases") or {}
    if model_name in aliases:
        raw = str(aliases[model_name])
        if raw.startswith("${") and raw.endswith("}"):
            env_key = raw[2:-1]
            return os.environ.get(env_key, model_name)
        return raw
    return model_name


def _build_argv(runner_config: Dict[str, Any], resolved_model: str, prompt: str, project_root: Path) -> List[str]:
    command: List[str] = [str(c) for c in (runner_config.get("command") or [])]
    result = []
    for item in command:
        item = item.replace("{{ resolved_model }}", resolved_model)
        item = item.replace("{{ project_root }}", str(project_root))
        item = item.replace("{{ prompt }}", prompt)
        result.append(item)
    return result


def _order_file_ready(output_path: Path, started_at: float) -> bool:
    """True when the runner has written a usable mandatory order file."""
    try:
        stat = output_path.stat()
        if stat.st_mtime < started_at - 1:
            return False
        data = json.loads(output_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    modules = data.get("modules") if isinstance(data, dict) else None
    return data.get("mandatory") is True and isinstance(modules, list) and bool(modules)


def _stop_runner_after_output(proc: subprocess.Popen[Any], _log: LogFn) -> None:
    """Stop a runner that already produced the required file but has not exited."""
    if proc.poll() is not None:
        return
    _log("[module-ordering] Required order file is valid; stopping runner.\n")
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def run_module_ordering(
    project_root: Path,
    runners: Dict[str, Any],
    runner_name: str,
    model_name: str,
    log_callback: Optional[LogFn] = None,
    stop_event: Optional[threading.Event] = None,
    phase_callback: Optional[Callable[[str], None]] = None,
    progress_callback: Optional[Callable[[str, int], None]] = None,
    provider_name: str = "",
) -> OrderingResult:
    """
    Execute the LLM-based module ordering step.

    Runs synchronously in a background thread. Reports coarse progress via
    ``progress_callback(label, percent)`` (0-100) and streams raw runner output
    via ``log_callback`` so callers can show a live progress bar + messages.
    """

    def _log(msg: str) -> None:
        if log_callback:
            log_callback(msg)

    def _phase(label: str) -> None:
        if phase_callback:
            phase_callback(label)

    def _progress(label: str, percent: int) -> None:
        if progress_callback:
            progress_callback(label, min(100, max(0, int(percent))))

    _progress("Scanning documentation structure...", 5)
    _phase("Reading documentation structure...")
    _log("[module-ordering] Starting module ordering analysis...\n")

    docs_dir = project_root / "input" / "documentation"
    if not docs_dir.is_dir() or not any(docs_dir.iterdir()):
        return OrderingResult(
            success=False,
            errors=["input/documentation/ is empty or does not exist. Run 'Validate documentation' first."],
        )

    runner_config = runners.get(runner_name)
    if not runner_config:
        return OrderingResult(
            success=False,
            errors=[f"Runner '{runner_name}' is not configured in runtime.config.yaml."],
        )

    if isinstance(runner_config, object) and hasattr(runner_config, "__dict__"):
        runner_dict = {k: getattr(runner_config, k) for k in vars(runner_config)}
    elif isinstance(runner_config, dict):
        runner_dict = runner_config
    else:
        runner_dict = {}

    import llm_settings

    resolved_model = _resolve_model(runner_dict, model_name)
    provider = llm_settings.normalize_provider(provider_name) or resolve_analyst_provider(project_root, runner_name)
    blockers = llm_settings.provider_errors(project_root, provider)
    if not blockers:
        problem = llm_settings.model_error(project_root, provider, resolved_model, fetch_missing=True)
        if problem:
            blockers = [f"Analyst: {problem}"]
    if blockers:
        return OrderingResult(success=False, errors=blockers)
    _log(f"[module-ordering] Runner: {runner_name} / provider: {provider} / model: {resolved_model}\n")

    prompt = _load_skill_prompt(project_root)
    if not prompt:
        return OrderingResult(
            success=False,
            errors=["module-ordering-policy.yaml not found or empty."],
        )

    _progress("Analyzing module/submodule content...", 15)
    digest = _build_documentation_digest(project_root)
    _log(
        f"[module-ordering] Documentation digest: "
        f"{len(digest.splitlines())} lines built for content-aware ordering.\n"
    )
    if digest:
        prompt = (
            prompt
            + "\n\n## Documentation content digest\n\n"
            "The following is an extracted digest (title, purpose, actors and tier) of every "
            "module/submodule in `input/documentation/`. Use it together with the directory "
            "names to reason about dependencies and ordering.\n\n"
            + digest
        )

    _progress("Preparing ordering prompt...", 25)
    argv = _build_argv(runner_dict, resolved_model, prompt, project_root)
    if not argv:
        return OrderingResult(
            success=False,
            errors=["Runner command is empty. Check runtime.config.yaml."],
        )

    _progress("Running ordering analysis (LLM)...", 30)
    _phase("Running ordering analysis (this may take a few minutes)...")
    _log(f"[module-ordering] Executing: {argv[0]}\n")

    env = os.environ.copy()
    # Inject the gateway URL and token from the shared runtime configuration.
    try:
        from runtime_launcher_config import load_launcher_runtime_config, resolve_runtime_value
        _runtime = load_launcher_runtime_config(project_root)
        for _k, _v in (_runtime.environment or {}).items():
            _resolved = resolve_runtime_value(str(_v), _runtime)
            if _resolved:
                env[_k] = _resolved
    except (OSError, ValueError) as exc:
        return OrderingResult(success=False, errors=[f"Cannot resolve runner environment: {exc}"])
    try:
        llm_settings.apply_overlay(env, llm_settings.runner_env(project_root, runner_name, provider, resolved_model))
    except llm_settings.LLMSettingsError as exc:
        return OrderingResult(success=False, errors=[str(exc)])

    output_path = project_root / "pre-migration" / "documentation-index" / "migration-order.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(project_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=False,
            bufsize=0,
            env=env,
        )
    except OSError as exc:
        return OrderingResult(success=False, errors=[f"Cannot start runner: {exc}"], exit_code=-1)

    import codecs
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    assert proc.stdout is not None
    started_at = time.time()
    output_ready_since: Optional[float] = None
    completed_from_output = False
    while True:
        if stop_event and stop_event.is_set():
            proc.terminate()
            proc.wait()
            return OrderingResult(success=False, errors=["Cancelled by user."], exit_code=130)

        if proc.poll() is not None:
            remaining = proc.stdout.read()
            if remaining:
                text = decoder.decode(remaining)
                if text:
                    _log(text)
            break

        ready, _, _ = select.select([proc.stdout], [], [], 1.0)
        if ready:
            raw = proc.stdout.read(4096)
            if raw:
                text = decoder.decode(raw)
                if text:
                    _log(text)

        if _order_file_ready(output_path, started_at):
            now = time.time()
            if output_ready_since is None:
                output_ready_since = now
                _progress("Ordering output written; waiting for runner to finish...", 88)
                _phase("Ordering output written; waiting for runner to finish...")
            elif now - output_ready_since >= 2.0:
                _progress("Validating ordering output...", 92)
                _phase("Validating ordering output...")
                _stop_runner_after_output(proc, _log)
                completed_from_output = True
                break
        else:
            output_ready_since = None
            if progress_callback:
                # Indeterminate LLM run: climb slowly toward 85 while waiting so
                # the user still sees the bar moving (no total-duration estimate).
                elapsed = time.time() - started_at
                pct = 30 + int(elapsed / 2.0)
                _progress("Running ordering analysis (LLM)...", min(pct, 85))

    rc = proc.wait()
    if rc != 0 and not completed_from_output:
        return OrderingResult(
            success=False,
            errors=[f"Runner exited with code {rc}."],
            exit_code=rc,
        )

    _progress("Validating ordering output...", 92)
    _phase("Validating ordering output...")
    if not output_path.is_file():
        return OrderingResult(
            success=False,
            errors=[
                f"Runner completed but {output_path.name} was not written. "
                "Check that the runner has Write tool permissions."
            ],
            exit_code=rc,
        )

    try:
        data = json.loads(output_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return OrderingResult(
            success=False,
            errors=[f"migration-order.json is not valid JSON: {exc}"],
            exit_code=rc,
        )

    modules = data.get("modules") or []
    if not isinstance(modules, list) or not modules:
        return OrderingResult(
            success=False,
            errors=["migration-order.json has no modules array."],
            exit_code=rc,
        )

    count = len(modules)
    submodule_count = sum(len(m.get("submodules") or []) for m in modules)
    confidence = data.get("confidence", "UNKNOWN")
    _log(
        f"[module-ordering] Order written: {count} modules, "
        f"{submodule_count} submodules, confidence={confidence}\n"
    )
    _log(f"[module-ordering] Output: {output_path}\n")
    _progress("Ordering complete", 100)

    return OrderingResult(
        success=True,
        output_path=output_path,
        exit_code=0,
    )
