"""
legacy_doc_prep_adapter.py - Integrates LegacyDocPrep as an explicit user-triggered action.

LegacyDocPrep is a pre-migration helper. The bundled copy lives at:
  pre-migration/legacy-doc-prep/

External fallback installations are also supported.

It is NEVER run automatically.  The user must select the option explicitly.
After a successful run, the generated documentation is copied to
input/documentation/ and processed through doc_intake to produce the
canonical module/submodule structure.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

import yaml
from workspace import MigrationPaths

# LegacyDocPrep discovery

_LEGACY_DOC_PREP_SEARCH_PATHS = [
    # Bundled pre-migration copy inside sem; preferred, no external dependency
    Path(__file__).parent.parent / "pre-migration" / "legacy-doc-prep",
    Path.home() / "workspace" / "herramientas_IA" / "legacy-doc-prep",
    Path.home() / "legacy-doc-prep",
    Path("/workspace/legacy-doc-prep"),
]

_LEGACY_DOC_PREP_MAIN_SCRIPT = "step1-with-costs.sh"
_LEGACY_DOC_PREP_STEP2_SCRIPT = "step2-with-costs.sh"
_LEGACY_DOC_PREP_STEP3_SCRIPT = "step3-with-costs.sh"
_LEGACY_DOC_PREP_OUTPUT_SUBDIR = "documentation" / Path("modules")    # relative inside the project dir


@dataclass
class LegacyDocPrepStatus:
    available: bool = False
    legacy_doc_prep_dir: Optional[Path] = None
    reason: str = ""


@dataclass
class LegacyDocPrepResult:
    success: bool = False
    generated_docs_dir: Optional[Path] = None
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    exit_code: int = -1


def detect_legacy_doc_prep() -> LegacyDocPrepStatus:
    """Locate the LegacyDocPrep installation without executing it."""
    if os.name == "nt" and shutil.which("sh") is None:
        return LegacyDocPrepStatus(
            available=False,
            reason="LegacyDocPrep requires sh on Windows. Install Git Bash/WSL or use Existing Documentation/Code Only.",
        )
    for candidate in _LEGACY_DOC_PREP_SEARCH_PATHS:
        step1 = candidate / _LEGACY_DOC_PREP_MAIN_SCRIPT
        if candidate.is_dir() and step1.exists():
            return LegacyDocPrepStatus(
                available=True,
                legacy_doc_prep_dir=candidate,
            )
    return LegacyDocPrepStatus(
        available=False,
        reason=(
            "LegacyDocPrepAnalyzer was not found in the expected paths: "
            + ", ".join(str(p) for p in _LEGACY_DOC_PREP_SEARCH_PATHS)
        ),
    )


def detect_legacy_code(project_config_path: Path) -> Optional[Path]:
    """Return the legacy code root if it exists and is non-empty.

    Reads explicit paths from project.config.json, then falls back to the
    repository convention input/code.
    """

    def _has_content(path: Path) -> bool:
        try:
            return path.is_dir() and any(child.name != ".gitkeep" for child in path.iterdir())
        except OSError:
            return False

    def _path_from_project(value: str) -> Path:
        p = Path(str(value or "").strip())
        return p if p.is_absolute() else project_root / p

    try:
        data = json.loads(project_config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}

    project_root = project_config_path.parent
    candidates: List[Path] = []

    frontend_root = (data.get("frontend") or {}).get("root_path") or ""
    if frontend_root:
        candidates.append(project_root / frontend_root)

    legacy_root = (data.get("legacy") or {}).get("root_path") or ""
    if legacy_root:
        candidates.append(project_root / legacy_root)

    candidates.append(project_root / "input" / "code")

    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if _has_content(path):
            return path
    return None


# Execution

_STEP_PHASE_LABELS = {
    "step1-with-costs.sh": "Step 1 - Module and submodule identification...",
    "step2-with-costs.sh": "Step 2 - Detailed submodule specification...",
    "step3-with-costs.sh": "Step 3 - Dependency & integration analysis...",
}


def run_legacy_doc_prep(
    legacy_doc_prep_dir: Path,
    legacy_code_path: Path,
    log_callback: Optional[Callable[[str], None]] = None,
    stop_event: Optional[threading.Event] = None,
    phase_callback: Optional[Callable[[str], None]] = None,
    runner_name: str = "",
    model_name: str = "",
) -> LegacyDocPrepResult:
    """
    Execute LegacyDocPrep step1 + step2 on the legacy code directory.

    This function runs synchronously in a background thread.
    Call it from a worker thread; use log_callback to push lines to the UI.

    Args:
        legacy_doc_prep_dir:    Directory containing step1-with-costs.sh.
        legacy_code_path: Root directory of the legacy source code.
        log_callback:     Called with each output line (may be None).
        stop_event:       Set to abort early.
        phase_callback:   Called with a human-readable phase label when a new step starts.
        runner_name:      Runner selected in the preflight dialog (copilot).
        model_name:       Model selected for the preparation phase.

    Returns:
        LegacyDocPrepResult with success flag and path to generated docs.
    """
    def _log(msg: str) -> None:
        if log_callback:
            log_callback(msg)
        else:
            print(msg, file=sys.stderr)

    def _phase(label: str) -> None:
        if phase_callback:
            phase_callback(label)

    step1 = legacy_doc_prep_dir / _LEGACY_DOC_PREP_MAIN_SCRIPT
    step2 = legacy_doc_prep_dir / _LEGACY_DOC_PREP_STEP2_SCRIPT
    step3 = legacy_doc_prep_dir / _LEGACY_DOC_PREP_STEP3_SCRIPT

    if not step1.exists():
        return LegacyDocPrepResult(
            success=False,
            errors=[f"Script not found: {step1}"],
        )

    # LegacyDocPrep expects the project directory as the first argument
    project_dir_arg = str(legacy_code_path)
    errors: List[str] = []
    env = os.environ.copy()
    selected_runner = (runner_name or env.get("LEGACY_DOC_PREP_RUNNER") or "").strip()
    selected_model = (model_name or env.get("LEGACY_DOC_PREP_MODEL") or "").strip()
    if not selected_runner:
        return LegacyDocPrepResult(
            success=False,
            errors=["Preparation runner is not defined for LegacyDocPrep."],
            exit_code=-1,
        )
    env["LEGACY_DOC_PREP_RUNNER"] = selected_runner
    # Step 3 distinguishes library source from previously migrated libraries.
    # Keep both inputs optional and read-only; neither is a generated output.
    project_root = Path(__file__).resolve().parent.parent
    runtime_config = Path(env.get("SEM_RUNTIME_CONFIG") or project_root / "orchestration" / "runtime.config.yaml")
    if not runtime_config.is_absolute():
        runtime_config = project_root / runtime_config
    try:
        runtime_data = yaml.safe_load(runtime_config.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        runtime_data = {}
    if not isinstance(runtime_data, dict):
        runtime_data = {}
    from runtime_launcher_config import load_launcher_runtime_config, resolve_runtime_value
    launcher_runtime = load_launcher_runtime_config(project_root)
    for key, value in launcher_runtime.environment.items():
        resolved = resolve_runtime_value(value, launcher_runtime)
        if resolved:
            env[key] = resolved
    library_config = dict(runtime_data)
    library_config["paths"] = dict(runtime_data.get("paths") or {})
    library_config["paths"]["legacy_code"] = str(legacy_code_path)
    library_paths = MigrationPaths(project_root, library_config)
    env.setdefault(
        "LEGACY_DOC_PREP_LIBS_PATH",
        str(library_paths.legacy_libraries),
    )
    env.setdefault(
        "LEGACY_DOC_PREP_MIGRATED_LIBS_PATH",
        str(library_paths.migrated_libraries),
    )
    if selected_model:
        env["LEGACY_DOC_PREP_MODEL"] = selected_model
        env["MODEL_ID"] = selected_model
    _log(
        f"[legacy_doc_prep] Selected runner: {selected_runner}"
        + (f" ({selected_model})" if selected_model else "")
        + "\n"
    )

    for step_script, step_name in [(step1, "Step 1"), (step2, "Step 2"), (step3, "Step 3")]:
        if not step_script.exists():
            _log(f"[legacy_doc_prep] {step_name}: script not found; skipping ({step_script})")
            continue

        if stop_event and stop_event.is_set():
            return LegacyDocPrepResult(success=False, errors=["Cancelled by user."], exit_code=130)

        phase_label = _STEP_PHASE_LABELS.get(step_script.name, f"Running {step_name}...")
        _phase(phase_label)
        _log(f"[legacy_doc_prep] Running {step_name}...")
        try:
            proc = subprocess.Popen(
                ["sh", str(step_script), project_dir_arg],
                cwd=str(legacy_doc_prep_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=False,
                bufsize=0,
                env=env,
            )
        except OSError as exc:
            return LegacyDocPrepResult(success=False, errors=[f"{step_name} could not start: {exc}"], exit_code=-1)

        decoder = __import__("codecs").getincrementaldecoder("utf-8")("replace")
        assert proc.stdout is not None
        while True:
            if stop_event and stop_event.is_set():
                proc.terminate()
                proc.wait()
                return LegacyDocPrepResult(success=False, errors=["Cancelled by user."], exit_code=130)
            raw = proc.stdout.read(4096)
            if not raw:
                break
            _log(decoder.decode(raw))
        proc.stdout.close()
        rc = proc.wait()
        _log(f"[legacy_doc_prep] {step_name} finished with exit code {rc}")

        if rc != 0:
            errors.append(f"{step_name} failed with exit code {rc}")
            return LegacyDocPrepResult(success=False, errors=errors, exit_code=rc)

    # Locate generated docs
    # LegacyDocPrep writes to <legacy_project_dir>/documentation/modules/
    gen_docs = legacy_code_path / "documentation" / "modules"
    if not gen_docs.is_dir() or not any(gen_docs.iterdir()):
        return LegacyDocPrepResult(
            success=False,
            errors=["LegacyDocPrep completed successfully but did not generate documentation in: " + str(gen_docs)],
            exit_code=0,
        )

    _log(f"[legacy_doc_prep] Documentation generated in: {gen_docs}")
    return LegacyDocPrepResult(success=True, generated_docs_dir=gen_docs, exit_code=0)


def copy_legacy_doc_prep_output_to_input(
    generated_docs_dir: Path,
    docs_input_dir: Path,
    log_callback: Optional[Callable[[str], None]] = None,
) -> List[str]:
    """
    Copy module directories from LegacyDocPrep output into input/documentation/.

    Skips directories that already exist to avoid overwriting.
    Returns list of warning messages.
    """
    def _log(msg: str) -> None:
        if log_callback:
            log_callback(msg)

    warnings: List[str] = []
    docs_input_dir.mkdir(parents=True, exist_ok=True)

    for src_module_dir in sorted(generated_docs_dir.iterdir()):
        if not src_module_dir.is_dir():
            continue
        target = docs_input_dir / src_module_dir.name
        if target.exists():
            warnings.append(f"Module '{src_module_dir.name}' already exists in input/documentation/; skipped.")
            _log(f"[legacy_doc_prep] SKIP {src_module_dir.name}; already exists")
            continue
        shutil.copytree(str(src_module_dir), str(target))
        _log(f"[legacy_doc_prep] Copied -> {target.name}")

    return warnings
