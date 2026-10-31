"""
tracing.py - Unified tracing module for shift88.

Centralizes:
- [trace] line generation (START / END / ARTIFACTS)
- Request metadata extraction from JSON lines
- Log noise filtering (thinking_tokens / estimated_tokens stream lines)

Every log lives under output/logs/:

  output/logs/
  ├── runs/<run_id>/            one folder per run
  │   ├── live.log              readable live log (filtered)
  │   ├── launcher.log          raw agent output (mg; token accounting)
  │   ├── events.jsonl          structured run events
  │   └── summary.md            run summary (mg)
  ├── runs/current -> <run_id>
  ├── modules/<module>/module.log                 mirror of live.log,
  ├── modules/<module>/<submodule>/submodule.log  accumulated across runs
  └── run_log.jsonl, task_history.md, failures.md, decisions.md,
      gaps_detected.md          cross-run files
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    from workspace import MigrationPaths


# Trace line generation


def agent_from_label(label: str) -> str:
    """Extract agent name from a label string."""
    if " · " in label:
        return label.split(" · ", 1)[0]
    if label.startswith("codegraph"):
        return "codegraph"
    return label.split()[0] if label else "command"


def _quote(value: str) -> str:
    if not value:
        return "''"
    if re.search(r"[^A-Za-z0-9_./:=+-]", value):
        return "'" + value.replace("'", "'\\''") + "'"
    return value


def summarize_argv(argv: List[str]) -> str:
    """Summarize a command argv, masking prompt content."""
    if not argv:
        return "<skip>"
    parts: List[str] = []
    skip_prompt = False
    for arg in argv:
        if skip_prompt:
            parts.append(f"<prompt {len(arg)} chars>")
            skip_prompt = False
            continue
        parts.append(arg)
        if arg in {"-p", "--prompt"}:
            skip_prompt = True
    text = " ".join(_quote(part) for part in parts)
    return text if len(text) <= 420 else text[:417] + "..."


def trace_start(
    label: str,
    argv: List[str],
    module: str = "",
    submodule: str = "",
) -> str:
    """Generate a [trace] START line."""
    agent = agent_from_label(label)
    context = f" module={module} submodule={submodule}" if module or submodule else ""
    return f"[trace] START agent={agent} label={label}{context} command={summarize_argv(argv)}\n"


def trace_end(
    label: str,
    rc: int,
    elapsed: float,
    module: str = "",
    submodule: str = "",
) -> str:
    """Generate a [trace] END line."""
    agent = agent_from_label(label)
    context = f" module={module} submodule={submodule}" if module or submodule else ""
    return f"[trace] END agent={agent} label={label}{context} exit={rc} elapsed={elapsed:.1f}s\n"


def artifact_trace(
    module: str,
    submodule: str,
    project_root: Path,
    paths: Optional["MigrationPaths"] = None,
) -> str:
    """Generate a [trace] ARTIFACTS line listing generated .md files."""
    if not module or not submodule:
        return ""
    if paths is not None:
        roots = [paths.specs_dir(module, submodule), paths.reports_dir(module, submodule)]
    else:
        roots = [
            project_root / "output" / "generated" / "specs" / module / submodule,
            project_root / "output" / "generated" / "reports" / module / submodule,
        ]
    found: List[str] = []
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.glob("*.md")):
            found.append(str(path.relative_to(project_root)))
    if not found:
        return ""
    shown = ", ".join(found[-6:])
    return f"[trace] ARTIFACTS submodule={submodule} files={shown}\n"


# ─────────────────────────────────────────────────────────────────────────────
# Request trace extraction
# ─────────────────────────────────────────────────────────────────────────────


def extract_request_trace(line: str) -> Dict[str, Any]:
    """Parse a JSON line and extract API tracing identifiers."""
    stripped = line.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return {}
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}

    def scalar(value: Any) -> Optional[str]:
        if isinstance(value, (str, int, float, bool)) and value != "":
            return str(value)
        return None

    def first_from(container: Any, keys: Tuple[str, ...]) -> Optional[str]:
        if not isinstance(container, dict):
            return None
        for key in keys:
            value = scalar(container.get(key))
            if value is not None:
                return value
        return None

    trace: Dict[str, Any] = {}
    event_type = scalar(payload.get("type"))
    if event_type:
        trace["event_type"] = event_type

    direct_mappings: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
        ("request_id", ("request_id", "requestId", "requestID", "api_request_id", "apiRequestId")),
        ("session_id", ("session_id", "sessionId", "sessionID")),
        ("message_id", ("message_id", "messageId", "messageID")),
        ("conversation_id", ("conversation_id", "conversationId")),
        ("run_id", ("run_id", "runId")),
        ("event_id", ("event_id", "eventId")),
    )
    for output_key, keys in direct_mappings:
        value = first_from(payload, keys)
        if value is not None:
            trace[output_key] = value

    for nested_key in ("message", "response", "result", "request", "metadata"):
        nested = payload.get(nested_key)
        if not isinstance(nested, dict):
            continue
        if "message_id" not in trace and nested_key == "message":
            value = first_from(nested, ("id", "message_id", "messageId", "messageID"))
            if value is not None:
                trace["message_id"] = value
        for output_key, keys in direct_mappings:
            if output_key in trace:
                continue
            value = first_from(nested, keys)
            if value is not None:
                trace[output_key] = value

    if "event_id" not in trace:
        value = first_from(payload, ("id",))
        if value is not None:
            trace["event_id"] = value
    return trace


# ─────────────────────────────────────────────────────────────────────────────
# 5 logging destinations — writers
# ─────────────────────────────────────────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _logs_root(project_root: Path, paths: Optional["MigrationPaths"] = None) -> Path:
    """output/logs/ — single root for every log (see module docstring)."""
    if paths is not None:
        return paths.logs_root
    return project_root / "output" / "logs"


def _ensure_log_dir(project_root: Path) -> Path:
    """output/logs/ for the cross-run files (run_log.jsonl, failures.md, ...)."""
    logs = _logs_root(project_root)
    logs.mkdir(parents=True, exist_ok=True)
    return logs


def append_tool_event(
    project_root: Path,
    run_id: str,
    event: Dict[str, Any],
    paths: Optional["MigrationPaths"] = None,
) -> None:
    """Append a structured JSON event to output/logs/runs/<run_id>/events.jsonl."""
    if not run_id:
        return
    run_dir = _migration_logs_dir(project_root, run_id, paths)
    run_dir.mkdir(parents=True, exist_ok=True)
    entry = {"ts": _now_iso(), **event}
    with open(run_dir / "events.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def append_run_log(project_root: Path, event: Dict[str, Any]) -> None:
    """Append a structured JSON event to output/logs/run_log.jsonl."""
    logs = _ensure_log_dir(project_root)
    entry = {"ts": _now_iso(), **event}
    with open(logs / "run_log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def append_task_history(
    project_root: Path,
    submodule: str,
    module: str = "",
    duration_s: float = 0.0,
    result: str = "success",
    notes: str = "",
) -> None:
    """Append a completed-task entry to task_history.md."""
    logs = _ensure_log_dir(project_root)
    line = (
        f"| {_now_iso()} | {module} | {submodule} | {result} | {duration_s:.1f}s |"
        + (f" {notes} |" if notes else " |")
        + "\n"
    )
    path = logs / "task_history.md"
    if not path.exists():
        header = "| timestamp | module | submodule | result | duration | notes |\n"
        header += "|-----------|--------|-----------|--------|----------|-------|\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(header)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)


def append_failure(
    project_root: Path,
    agent: str,
    error: str,
    attempt: int = 1,
    module: str = "",
    submodule: str = "",
    context: str = "",
) -> None:
    """Append a failure entry to failures.md."""
    logs = _ensure_log_dir(project_root)
    path = logs / "failures.md"
    entry = (
        f"### {_now_iso()} — {agent}\n\n"
        f"- **Module:** {module}/{submodule}\n"
        f"- **Attempt:** {attempt}\n"
        f"- **Error:** {error}\n"
    )
    if context:
        entry += f"- **Context:** {context}\n"
    entry += "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(entry)


def append_decision(
    project_root: Path,
    decision: str,
    reason: str = "",
    agent: str = "orchestrator",
    module: str = "",
    submodule: str = "",
) -> None:
    """Append a runtime decision to decisions.md."""
    logs = _ensure_log_dir(project_root)
    path = logs / "decisions.md"
    entry = (
        f"### {_now_iso()} — {agent}\n\n"
        f"- **Decision:** {decision}\n"
    )
    if reason:
        entry += f"- **Reason:** {reason}\n"
    if module or submodule:
        entry += f"- **Scope:** {module}/{submodule}\n"
    entry += "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(entry)


def append_gap(
    project_root: Path,
    gap: str,
    source: str = "qa",
    severity: str = "medium",
    module: str = "",
    submodule: str = "",
) -> None:
    """Append a detected gap to gaps_detected.md."""
    logs = _ensure_log_dir(project_root)
    path = logs / "gaps_detected.md"
    entry = (
        f"### {_now_iso()} — [{severity}] {source}\n\n"
        f"- **Gap:** {gap}\n"
    )
    if module or submodule:
        entry += f"- **Scope:** {module}/{submodule}\n"
    entry += "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(entry)


# ─────────────────────────────────────────────────────────────────────────────
# output/logs/ — live migration log writers
# ─────────────────────────────────────────────────────────────────────────────


def _migration_logs_dir(
    project_root: Path,
    run_id: str,
    paths: Optional["MigrationPaths"] = None,
) -> Path:
    """output/logs/runs/<run_id>/ — every per-run log file lives here."""
    if paths is not None:
        return paths.run_log_dir(run_id)
    return _logs_root(project_root) / "runs" / run_id


def _get_host_gateway_ip() -> str:
    """Read /proc/net/route to get the default gateway IP (= real host IP in Docker)."""
    try:
        with open("/proc/net/route", "r", encoding="ascii") as f:
            for line in f.readlines()[1:]:
                fields = line.strip().split()
                if len(fields) >= 3 and fields[1] == "00000000":
                    gateway_bytes = bytes.fromhex(fields[2])[::-1]
                    return socket.inet_ntoa(gateway_bytes)
    except (OSError, ValueError):
        pass
    return ""


def _get_host_info() -> tuple:
    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = "unknown"
    ip = _get_host_gateway_ip()
    if not ip:
        try:
            ip = socket.gethostbyname(hostname)
        except OSError:
            ip = "127.0.0.1"
    return hostname, ip


def init_migration_live_log(
    project_root: Path,
    run_id: str,
    paths: Optional["MigrationPaths"] = None,
) -> Path:
    """Create output/logs/runs/<run_id>/live.log. Returns the run log dir."""
    run_log_dir = _migration_logs_dir(project_root, run_id, paths)
    run_log_dir.mkdir(parents=True, exist_ok=True)
    logs_base = run_log_dir.parent
    current_link = logs_base / "current"
    try:
        if current_link.is_symlink() or current_link.exists():
            current_link.unlink()
        current_link.symlink_to(run_log_dir.relative_to(logs_base))
    except (OSError, NotImplementedError):
        pass
    hostname, ip = _get_host_info()
    header = (
        f"[live] run_id={run_id}  started={_now_iso()}"
        f"  host={hostname}  ip={ip}\n"
    )
    with open(run_log_dir / "live.log", "a", encoding="utf-8") as f:
        f.write(header)
    return run_log_dir


def write_live_log(
    project_root: Path,
    run_id: str,
    text: str,
    paths: Optional["MigrationPaths"] = None,
) -> None:
    """Append text to output/logs/runs/<run_id>/live.log, prefixing each line with [HH:MM:SS].

    When a module/submodule scope is active for ``run_id`` (see
    :func:`set_live_log_scope`), the same text is mirrored to its module logs.
    """
    path = _migration_logs_dir(project_root, run_id, paths) / "live.log"
    if not path.parent.exists():
        return
    now = datetime.now().strftime("%H:%M:%S")
    lines = text.splitlines(keepends=True)
    parts: List[str] = []
    for line in lines:
        if line.strip():
            parts.append(f"[{now}] {line}" if not line.startswith(f"[{now}]") else line)
        else:
            parts.append(line)
    stamped = "".join(parts)
    if not stamped:
        return
    if not stamped.endswith("\n"):
        stamped += "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(stamped)
    _mirror_to_scope_logs(run_id, stamped)


def append_orchestration_event(
    project_root: Path,
    run_id: str,
    event: Dict[str, Any],
    paths: Optional["MigrationPaths"] = None,
) -> None:
    """Append a human-readable event line to output/logs/runs/<run_id>/live.log."""
    log_dir = _migration_logs_dir(project_root, run_id, paths)
    if not log_dir.exists():
        return
    ts = _now_iso()
    event_name = event.get("event", "event")
    extras = {k: v for k, v in event.items() if k != "event"}
    parts = [f"{k}={v}" for k, v in extras.items() if v not in (None, "", [])]
    line = f"[{ts}] [event] {event_name}"
    if parts:
        line += " · " + " · ".join(parts)
    line += "\n"
    try:
        with open(log_dir / "live.log", "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    _mirror_to_scope_logs(run_id, line)


# ─────────────────────────────────────────────────────────────────────────────
# output/logs/modules/ — per module/submodule logs (mirror of live.log)
#
#   modules/<module>/module.log                 every run of any submodule
#   modules/<module>/<submodule>/submodule.log  every run of that submodule
#
# Both files accumulate across runs; each run opens with a header line and
# closes with a footer carrying the exit code. Same <module>/<submodule> keys
# as output/generated/reports/.
# ─────────────────────────────────────────────────────────────────────────────

MODULE_LOG_NAME = "module.log"
SUBMODULE_LOG_NAME = "submodule.log"


@dataclass(frozen=True)
class _LogScope:
    module: str
    submodule: str
    submodule_log: Path
    module_log: Path


_LIVE_LOG_SCOPES: Dict[str, _LogScope] = {}
_LIVE_LOG_SCOPES_LOCK = threading.Lock()


def _safe_log_segment(value: str) -> str:
    segment = str(value or "").replace("/", "_").replace("\\", "_").strip()
    return segment if segment not in ("", ".", "..") else "_"


def module_logs_root(project_root: Path, paths: Optional["MigrationPaths"] = None) -> Path:
    """Root of the per module/submodule logs: output/logs/modules/."""
    return _logs_root(project_root, paths) / "modules"


def module_log_path(project_root: Path, module: str, paths: Optional["MigrationPaths"] = None) -> Path:
    """output/logs/modules/<module>/module.log"""
    return module_logs_root(project_root, paths) / _safe_log_segment(module) / MODULE_LOG_NAME


def submodule_log_path(
    project_root: Path,
    module: str,
    submodule: str,
    paths: Optional["MigrationPaths"] = None,
) -> Path:
    """output/logs/modules/<module>/<submodule>/submodule.log"""
    return (
        module_logs_root(project_root, paths)
        / _safe_log_segment(module)
        / _safe_log_segment(submodule)
        / SUBMODULE_LOG_NAME
    )


def _append_scope_block(path: Path, block: str) -> None:
    """Append a header/footer block, separated by a blank line from previous runs."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        needs_gap = path.exists() and path.stat().st_size > 0
        with open(path, "a", encoding="utf-8") as f:
            f.write(("\n" if needs_gap else "") + block)
    except OSError:
        pass


def _mirror_to_scope_logs(run_id: str, text: str) -> None:
    if not run_id or not text:
        return
    with _LIVE_LOG_SCOPES_LOCK:
        scope = _LIVE_LOG_SCOPES.get(run_id)
    if scope is None:
        return
    for path in (scope.submodule_log, scope.module_log):
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(text)
        except OSError:
            pass


def set_live_log_scope(
    project_root: Path,
    run_id: str,
    module: str,
    submodule: str,
    paths: Optional["MigrationPaths"] = None,
) -> Optional[Path]:
    """Mirror everything written to the live log of ``run_id`` into the module logs.

    Writes a run header to ``submodule.log`` and ``module.log``. Calling it again
    with the same module/submodule is a no-op; with a different one, the previous
    scope is closed first. Empty module/submodule leaves the current scope as is.
    Returns the submodule log path, or None when no scope was set.
    """
    if not run_id or not module or not submodule:
        return None
    sub_log = submodule_log_path(project_root, module, submodule, paths)
    with _LIVE_LOG_SCOPES_LOCK:
        current = _LIVE_LOG_SCOPES.get(run_id)
    if current is not None:
        if current.submodule_log == sub_log:
            return sub_log
        clear_live_log_scope(run_id)
    scope = _LogScope(module, submodule, sub_log, module_log_path(project_root, module, paths))
    header = (
        f"===== [run] run_id={run_id}  started={_now_iso()}"
        f"  module={module}  submodule={submodule} =====\n"
    )
    _append_scope_block(scope.submodule_log, header)
    _append_scope_block(scope.module_log, header)
    with _LIVE_LOG_SCOPES_LOCK:
        _LIVE_LOG_SCOPES[run_id] = scope
    return sub_log


def clear_live_log_scope(run_id: str, rc: Optional[int] = None) -> None:
    """Stop mirroring ``run_id`` and write the run footer (with exit code when known)."""
    with _LIVE_LOG_SCOPES_LOCK:
        scope = _LIVE_LOG_SCOPES.pop(run_id, None)
    if scope is None:
        return
    exit_part = f"  exit={rc}" if rc is not None else ""
    footer = f"===== [run] run_id={run_id}  finished={_now_iso()}{exit_part} =====\n"
    for path in (scope.submodule_log, scope.module_log):
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(footer)
        except OSError:
            pass



# ─────────────────────────────────────────────────────────────────────────────
# Log rotation and live log reading — shared by mg.py and the dashboard API
# ─────────────────────────────────────────────────────────────────────────────


def run_logrotate(config_path: str = "/app/logrotate.sem") -> None:
    """Invoke logrotate explicitly without a permanent daemon. Silent on failure."""
    try:
        subprocess.run(
            ["logrotate", "--state", "/tmp/sem-logrotate.status", config_path],
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def read_live_log_tail(
    project_root: Path,
    run_id: str,
    tail: int = 80,
    paths: Optional["MigrationPaths"] = None,
) -> List[str]:
    """Return the last `tail` lines of output/logs/runs/<run_id>/live.log.

    Works for every headless run (mg CLI or dashboard) — all write to the
    same path via init_migration_live_log / write_live_log.
    Raises FileNotFoundError if the run does not have a live log.
    """
    path = _migration_logs_dir(project_root, run_id, paths) / "live.log"
    if not path.exists():
        raise FileNotFoundError(f"No live log found for run {run_id}: {path}")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return lines[-max(1, tail):]


# ─────────────────────────────────────────────────────────────────────────────
# High-level semantic trace functions — called by mg.py and the headless core
# ─────────────────────────────────────────────────────────────────────────────


def trace_run_started(project_root: Path, run_id: str, model: str) -> None:
    """Emit run_started as an [event] line in live.log."""
    append_orchestration_event(project_root, run_id, {"event": "run_started", "model": model})


def trace_command_started(
    project_root: Path,
    run_id: str,
    command_id: str,
    agent: str,
    module: str,
    submodule: str,
    label: str,
    command_log_path: str,
) -> None:
    """Emit agent_command_started as an [event] line in live.log."""
    append_orchestration_event(project_root, run_id, {
        "event": "agent_command_started",
        "command_id": command_id,
        "agent": agent,
        "module": module,
        "submodule": submodule,
        "label": label,
        "command_log": command_log_path,
    })


def trace_stream_started(project_root: Path, run_id: str, command_id: str, agent: str, pid: int) -> None:
    """Emit stdout_stream_started as an [event] line in live.log."""
    append_orchestration_event(project_root, run_id, {
        "event": "stdout_stream_started",
        "command_id": command_id,
        "agent": agent,
        "pid": pid,
    })


def trace_stream_ended(project_root: Path, run_id: str, command_id: str, agent: str) -> None:
    """Emit stdout_stream_ended as an [event] line in live.log."""
    append_orchestration_event(project_root, run_id, {
        "event": "stdout_stream_ended",
        "command_id": command_id,
        "agent": agent,
    })


def trace_artifact_validation(
    project_root: Path,
    run_id: str,
    command_id: str,
    agent: str,
    module: str,
    submodule: str,
    artifact_error: str,
) -> None:
    """Emit artifact_validation_completed as an [event] line in live.log.

    artifact_error is the return value of _agent_artifacts_error: empty string means OK,
    non-empty means validation failed.
    """
    append_orchestration_event(project_root, run_id, {
        "event": "artifact_validation_completed",
        "command_id": command_id,
        "agent": agent,
        "module": module,
        "submodule": submodule,
        "passed": not artifact_error,
        "error": artifact_error,
    })


def trace_command_completed(
    project_root: Path,
    run_id: str,
    command_id: str,
    agent: str,
    module: str,
    submodule: str,
    label: str,
    exit_code: int,
    elapsed_s: float,
) -> None:
    """Emit agent_command_completed as an [event] line in live.log."""
    append_orchestration_event(project_root, run_id, {
        "event": "agent_command_completed",
        "command_id": command_id,
        "agent": agent,
        "module": module,
        "submodule": submodule,
        "label": label,
        "exit_code": exit_code,
        "elapsed_s": round(elapsed_s, 2),
    })


def trace_run_lifecycle(
    project_root: Path,
    run_id: str,
    event: str,
    module: str,
    submodule: str,
    rc: int = 0,
) -> None:
    """Emit a run lifecycle event (run_started, submodule_completed, migration_completed,
    migration_stopped) to output/logs/runs/<run_id>/events.jsonl."""
    payload: Dict[str, Any] = {"event": event, "module": module, "submodule": submodule}
    if event in ("migration_completed", "migration_stopped"):
        payload["rc"] = rc
    append_tool_event(project_root, run_id, payload)


def trace_output_git_commit(
    project_root: Path,
    run_id: str,
    *,
    module: str,
    submodule: str,
    kind: str,
    commit_sha: str,
    branch: str,
    repository: str,
    pushed: bool,
    error: str = "",
) -> None:
    """Emit an output_git_commit event to output/logs/runs/<run_id>/events.jsonl.

    Consumed by the dashboard to associate each submodule with its commit SHA.
    ``repository`` must already be masked (no credentials).
    """
    append_tool_event(project_root, run_id, {
        "event": "output_git_commit",
        "module": module,
        "submodule": submodule,
        "kind": kind,
        "commit_sha": commit_sha,
        "branch": branch,
        "repository": repository,
        "pushed": pushed,
        "error": error,
    })
