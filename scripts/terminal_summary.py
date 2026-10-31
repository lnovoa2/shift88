"""
terminal_summary.py — Core module (bloque 1) for terminal run summary.

Builds, persists, and reads the terminal-summary artefact written under
output/run-status/<run_id>/ for audit and support purposes.

The shared headless engine calls this module so the CLI and dashboard
use the same summary contract.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    from workspace import MigrationPaths


_ERROR_PATTERNS = [
    r"(?:error|exception|expired|invalid|failed|aborted)[^\n]{0,200}",
    r"exit code \d+[^\n]{0,100}",
]
_MAX_MESSAGE_CHARS = 200
_LOG_TAIL_BYTES = 2000

def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_timestamp(value: str) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _relative_log_path(project_root: Path, log_path: Path) -> str:
    try:
        return str(log_path.resolve().relative_to(project_root.resolve()))
    except ValueError:
        return str(log_path)


def _default_log_path(
    project_root: Path,
    run_id: str,
    paths: Optional["MigrationPaths"] = None,
) -> Path:
    run_dir = paths.run_log_dir(run_id) if paths is not None else project_root / "output" / "logs" / "runs" / run_id
    launcher_log = run_dir / "launcher.log"
    if launcher_log.exists():
        return launcher_log
    return run_dir / "live.log"


def terminal_summary_path(
    project_root: Path,
    run_id: str,
    paths: Optional["MigrationPaths"] = None,
) -> Path:
    if paths is not None:
        return paths.run_status_dir(run_id) / "terminal-summary.json"
    return project_root / "output" / "run-status" / run_id / "terminal-summary.json"


def extract_error_message(log_path: Path, rc: int) -> str:
    last = ""
    try:
        if log_path.exists():
            raw = log_path.read_text(encoding="utf-8", errors="replace")
            last = raw[-_LOG_TAIL_BYTES:]
    except OSError:
        pass

    for pattern in _ERROR_PATTERNS:
        m = re.search(pattern, last, re.IGNORECASE)
        if m:
            return m.group(0).strip()[:_MAX_MESSAGE_CHARS]

    lines = [ln.strip() for ln in last.splitlines() if ln.strip()]
    return lines[-1][:_MAX_MESSAGE_CHARS] if lines else f"Exit code {rc}"


_CONFIG_FAILURES = (
    ("output_git", r"output git preflight failed: (.+)"),
)


_STACK_VALIDATOR_FAILURE = re.compile(r"stack validator failed after (\d+) fix attempts \((.+?)\); stopping migration")


def _stack_validator_failure(log_path: Path) -> Optional[str]:
    """Human-readable cause when the run stopped because the local stack validator kept failing."""
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")[-_LOG_TAIL_BYTES:]
    except OSError:
        return None
    matches = _STACK_VALIDATOR_FAILURE.findall(raw)
    if not matches:
        return None
    attempts, cause = matches[-1]
    return f"Stack validator failed after {attempts} fix attempts: {cause}"[:_MAX_MESSAGE_CHARS]


def _config_failure(log_path: Path) -> Optional[Tuple[str, str]]:
    """(kind, message) when the run failed on an output preflight the user can fix in Configuration."""
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")[-_LOG_TAIL_BYTES:]
    except OSError:
        return None
    for kind, pattern in _CONFIG_FAILURES:
        match = re.search(pattern, raw)
        if match:
            return kind, match.group(1).strip()[:_MAX_MESSAGE_CHARS]
    return None


def build_terminal_summary(
    run_id: str,
    module: str,
    submodule: str,
    rc: int,
    manual_stop: bool,
    started_at: str,
    agent_key: str,
    project_root: Path,
    log_path: Optional[Path] = None,
    steps: Optional[List[Dict[str, Any]]] = None,
    cause: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    finished_at = _format_utc(datetime.now(timezone.utc))

    started_dt = _parse_timestamp(started_at)
    finished_dt = _parse_timestamp(finished_at)
    if started_dt is not None and finished_dt is not None:
        elapsed = int((finished_dt - started_dt).total_seconds())
    else:
        elapsed = 0

    if manual_stop:
        terminal_status = "aborted"
    elif rc == 0:
        terminal_status = "completed"
    else:
        terminal_status = "failed"

    log_path_abs = log_path or _default_log_path(project_root, run_id)
    log_path_rel = _relative_log_path(project_root, log_path_abs)

    failure_block: Optional[Dict[str, Any]] = None
    if not manual_stop and rc != 0:
        phase = agent_key or "run"
        message = extract_error_message(log_path_abs, rc)
        failure_block = {
            "phase": phase,
            "agent": agent_key or None,
            "exit_code": rc,
            "message": message,
            "log_path": log_path_rel,
        }
        if cause:
            failure_block["message"] = f"{cause.get('title')}: {cause.get('detail')}"[:_MAX_MESSAGE_CHARS]
            failure_block["cause"] = cause
        else:
            config_failure = _config_failure(log_path_abs)
            if config_failure:
                # Fixable from the dashboard: the matching Configuration card becomes editable.
                failure_block["kind"], failure_block["message"] = config_failure
            else:
                validator_failure = _stack_validator_failure(log_path_abs)
                if validator_failure:
                    failure_block["message"] = validator_failure

    payload: Dict[str, Any] = {
        "run_id": run_id,
        "terminal_status": terminal_status,
        "manual_stop": manual_stop,
        "started_at": started_at,
        "finished_at": finished_at,
        "elapsed_seconds": elapsed,
        "module": module,
        "submodule": submodule,
        "log_path": log_path_rel,
        "steps": list(steps or []),
    }
    if failure_block is not None:
        payload["failure"] = failure_block

    return payload


def write_terminal_summary(
    payload: Dict[str, Any],
    project_root: Path,
    paths: Optional["MigrationPaths"] = None,
) -> Path:
    run_id: str = str(payload.get("run_id") or datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S"))
    if paths is not None:
        out_dir = paths.run_status_dir(run_id)
    else:
        out_dir = project_root / "output" / "run-status" / run_id
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        import tempfile
        out_dir = Path(tempfile.mkdtemp(prefix=f"mg-run-status-{run_id}-"))

    json_path = out_dir / "terminal-summary.json"
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    manual_stop: bool = bool(payload.get("manual_stop"))
    terminal_status: str = str(payload.get("terminal_status", "unknown"))
    module: str = str(payload.get("module", ""))
    submodule: str = str(payload.get("submodule", ""))
    started_at: str = str(payload.get("started_at", ""))
    finished_at: str = str(payload.get("finished_at", ""))
    elapsed: int = int(payload.get("elapsed_seconds", 0))
    log_path: str = str(payload.get("log_path", ""))

    status_label = "Manual stop" if manual_stop else terminal_status.capitalize()
    md_lines = [
        f"# Terminal Summary — {run_id}",
        "",
        f"- **Status**: {status_label}",
        f"- **Module**: {module}",
        f"- **Submodule**: {submodule}",
        f"- **Started**: {started_at}",
        f"- **Finished**: {finished_at}",
        f"- **Elapsed**: {elapsed}s",
        f"- **Manual stop**: {manual_stop}",
        f"- **Log**: `{log_path}`",
    ]
    steps = payload.get("steps")
    if isinstance(steps, list) and steps:
        md_lines += ["", "## Steps"]
        for step in steps:
            if isinstance(step, dict):
                md_lines.append(f"- **{step.get('name', '')}**: {step.get('status', '')}")

    failure = payload.get("failure")
    if failure and isinstance(failure, dict):
        md_lines += [
            "",
            "## Failure",
            f"- **Phase**: {failure.get('phase', '')}",
            f"- **Agent**: {failure.get('agent') or '-'}",
            f"- **Exit code**: {failure.get('exit_code', '')}",
            f"- **Message**: {failure.get('message', '')}",
            f"- **Log**: `{failure.get('log_path', '')}`",
        ]

    md_path = out_dir / "terminal-summary.md"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    return out_dir


def read_terminal_summary(
    project_root: Path,
    run_id: str,
    paths: Optional["MigrationPaths"] = None,
) -> Optional[Dict[str, Any]]:
    run_id = str(run_id or "").strip()
    if not run_id or "/" in run_id or "\\" in run_id:
        return None
    json_path = terminal_summary_path(project_root, run_id, paths)
    if not json_path.exists():
        return None
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    _tag_config_failure(data, project_root, run_id, paths)
    return data


def _tag_config_failure(
    data: Dict[str, Any], project_root: Path, run_id: str, paths: Optional["MigrationPaths"] = None
) -> None:
    """Mark summaries of runs that failed on a fixable output preflight (also those written before ``kind`` existed)."""
    failure = data.get("failure")
    if not isinstance(failure, dict) or failure.get("kind") or failure.get("cause"):
        return
    found = _config_failure(_default_log_path(project_root, run_id, paths))
    if found:
        failure["kind"], failure["message"] = found


def read_latest_terminal_summary(project_root: Path) -> Optional[Dict[str, Any]]:
    run_status_dir = project_root / "output" / "run-status"
    if not run_status_dir.is_dir():
        return None

    candidates = sorted(
        (p for p in run_status_dir.iterdir() if p.is_dir()),
        key=lambda p: (p / "terminal-summary.json").stat().st_mtime
        if (p / "terminal-summary.json").exists()
        else p.stat().st_mtime,
        reverse=True,
    )
    for candidate in candidates:
        json_path = candidate / "terminal-summary.json"
        if json_path.exists():
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                continue
    return None
