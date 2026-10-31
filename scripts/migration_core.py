"""UI-agnostic migration Core shared by the CLI and embedded front-ends.

The headless engine (``HeadlessMigrator`` in :mod:`headless_engine`) contains
the orchestration logic and imports no CLI or GUI code, so it *is* the common Core. This
module exposes it under a UI-neutral name and adds two things every non-CLI
front-end needs but the plain CLI does not:

* live event/log forwarding through an injectable :class:`EventSink`, and
* cooperative, in-process cancellation (``request_stop``) that does **not** rely
  on sending a POSIX signal to the current process — essential when the run
  executes in a background thread inside a long-lived server or GUI.

The CLI keeps using ``HeadlessMigrator`` directly (signal-based stop); embedded
front-ends use :class:`MigrationCore`.
"""
from __future__ import annotations

import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Protocol, runtime_checkable

from error_groups import BEST_EFFORT
from headless_engine import HeadlessMigrator, MgError  # re-exported for callers
from process_utils import terminate_process_tree

__all__ = ["MigrationCore", "MigrationEvent", "EventSink", "HeadlessMigrator", "MgError"]


@dataclass
class MigrationEvent:
    """A single event emitted by the Core while a migration runs.

    ``kind`` is ``"log"`` for raw console output or ``"event"`` for a structured
    lifecycle event (command_started, migration_completed, ...).
    """

    kind: str
    name: str = ""
    text: str = ""
    label: str = ""
    agent: str = ""
    module: str = ""
    submodule: str = ""
    fields: Dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class EventSink(Protocol):
    """Receives live events from the Core. All methods are optional to call."""

    def emit(self, event: MigrationEvent) -> None: ...

    def should_stop(self) -> bool: ...


class MigrationCore(HeadlessMigrator):
    """Headless engine wired for embedded (server/GUI) use.

    Adds an optional :class:`EventSink` and a thread-safe stop flag on top of the
    shared ``HeadlessMigrator`` orchestration. Instantiate one per run and keep a
    reference so the owning front-end can call :meth:`request_stop`.
    """

    def __init__(self, project_root: Path, event_sink: Optional[EventSink] = None) -> None:
        super().__init__(project_root)
        self.event_sink = event_sink
        self._stop_event = threading.Event()

    # -- cancellation --------------------------------------------------------
    def request_stop(self) -> None:
        """Cooperatively stop the active run from another thread.

        Sets the stop flag (so no further plan steps start), terminates the child
        agent process currently streaming output (so the running step returns),
        and marks state as ``stop_requested`` so :meth:`start` finalizes the run
        as ``stopped`` rather than ``failed``.

        Raises :class:`MgError` when the stop state cannot be persisted or the
        agent process cannot be terminated, so callers never report a silent
        success.
        """
        self._stop_event.set()
        failures = []
        # Write stop_requested BEFORE killing the subprocess so the migration
        # thread always reads it when it resumes after the process exits.
        try:
            self._write_status_patch({"stop_requested": True, "status": "stopping", "updated_at": self._now()})
        except OSError as exc:
            failures.append(f"could not persist stop request: {exc}")
        proc = self.current_process
        if proc is not None:
            try:
                terminate_process_tree(proc)
            except (OSError, subprocess.SubprocessError) as exc:
                failures.append(f"could not terminate agent process {proc.pid}: {exc}")
        if failures:
            message = "Stop requested but " + "; ".join(failures)
            self._log(f"[mg] error: {message}\n")
            raise MgError(message, 1)

    def _interrupted(self) -> bool:
        if self._stop_event.is_set():
            return True
        # Allow external processes (mg stop, CLI) to signal stop via state file.
        # This makes compose/dashboard and standalone CLI use the same mechanism.
        # _read_json already maps unreadable/corrupt state to {}.
        if self._read_json(self.current_state_path).get("stop_requested"):
            self._stop_event.set()
            return True
        sink = self.event_sink
        if sink is not None:
            try:
                if sink.should_stop():
                    return True
            except BEST_EFFORT as exc:  # noqa: BLE001 - third-party sink must not break the run
                HeadlessMigrator._log(self, f"[mg] warning: event sink should_stop failed: {exc}\n")
        return False

    # -- event forwarding ----------------------------------------------------
    def _emit(self, event: MigrationEvent) -> None:
        sink = self.event_sink
        if sink is None:
            return
        try:
            sink.emit(event)
        except BEST_EFFORT as exc:  # noqa: BLE001 - third-party sink must not break the run
            # Base logger only: self._log would re-emit to the failing sink.
            HeadlessMigrator._log(self, f"[mg] warning: event sink emit failed: {exc}\n")

    def _log(self, text: str) -> None:
        super()._log(text)
        self._emit(MigrationEvent(kind="log", text=text))

    def _append_event(self, event: str, label: str, agent: str, module: str, submodule: str, **extra: Any) -> None:
        super()._append_event(event, label, agent, module, submodule, **extra)
        self._emit(MigrationEvent(
            kind="event", name=event, label=label, agent=agent,
            module=module, submodule=submodule, fields=dict(extra),
        ))
