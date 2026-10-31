"""In-memory progress of the running Skill Creator operation, polled by the dashboard."""
from __future__ import annotations

import threading
import time

_LOCK = threading.Lock()
_STATE: dict[str, object] = {"step": "", "started": 0.0}


def begin(step: str) -> None:
    with _LOCK:
        _STATE.update(step=step, started=time.time())


def report(step: str) -> None:
    with _LOCK:
        _STATE["step"] = step
        if not _STATE["started"]:
            _STATE["started"] = time.time()


def snapshot() -> dict[str, object]:
    with _LOCK:
        started = float(_STATE["started"])  # type: ignore[arg-type]
        return {"step": _STATE["step"], "elapsed": int(time.time() - started) if started else 0}
