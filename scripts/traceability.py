"""Per-submodule traceability: live snapshot plus a persistent archive.

The live snapshot is derived from data the engine already writes:
- step markers (``<state_root>/done/<module>/<submodule>/<agent>.done``);
- terminal run summaries (``output/run-status/<run_id>/terminal-summary.json``);
- per-submodule logs (``output/logs/modules/<module>/<submodule>/submodule.log``).

Clean empties ``output/generated``, ``run-status`` and ``logs/modules``. Before that,
``archive_snapshot`` copies the snapshot, run summaries and submodule logs to
``<output>/logs/history/<id>/``, which clean preserves, so the traceability of
earlier migrations is not lost.
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

HISTORY_DIRNAME = "history"
SNAPSHOT_FILE = "traceability.json"
ARCHIVE_ID_RE = re.compile(r"^\d{8}-\d{6}(-\d+)?$")
LOG_TAIL_MAX = 2000
_ACTIVE = {"starting", "running", "stopping"}


def history_root(output_root: Path) -> Path:
    return Path(output_root) / "logs" / HISTORY_DIRNAME


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pipeline(engine: Any) -> List[str]:
    agents = [engine.prepare_agent, *engine.implement_agents, engine.qa_agent, engine.fix_agent, "qa-fix-loop"]
    return [a for a in dict.fromkeys(agents) if a]


def _run_summaries(run_status_dir: Path) -> List[Dict[str, Any]]:
    runs: List[Dict[str, Any]] = []
    if not run_status_dir.is_dir():
        return runs
    for entry in run_status_dir.iterdir():
        data = _read_json(entry / "terminal-summary.json") if entry.is_dir() else None
        if not data:
            continue
        failure = data.get("failure") if isinstance(data.get("failure"), dict) else {}
        runs.append({
            "run_id": str(data.get("run_id") or entry.name),
            "status": str(data.get("terminal_status") or "unknown"),
            "started_at": data.get("started_at"),
            "finished_at": data.get("finished_at"),
            "elapsed_seconds": data.get("elapsed_seconds"),
            "module": str(data.get("module") or ""),
            "submodule": str(data.get("submodule") or ""),
            "failure_step": str(failure.get("phase") or failure.get("agent") or ""),
            "failure_message": str(failure.get("message") or ""),
        })
    runs.sort(key=lambda r: str(r.get("started_at") or r["run_id"]), reverse=True)
    return runs


def _submodule_state(
    done: Dict[str, bool], applicable: bool, last_run: Optional[Dict[str, Any]], active: bool, blocked: bool = False
) -> str:
    if not applicable:
        return "not_applicable"
    if done.get("qa-fix-loop"):
        return "completed"
    if active:
        return "running"
    if blocked:
        return "blocked"
    if last_run and last_run["status"] in {"failed", "stopped", "stale", "aborted"}:
        return {"stale": "failed", "aborted": "stopped"}.get(last_run["status"], last_run["status"])
    return "in_progress" if any(done.values()) else "pending"


def build_snapshot(engine: Any) -> Dict[str, Any]:
    """Return the current per-submodule traceability without side effects."""
    steps = _pipeline(engine)
    runs = _run_summaries(engine.paths.output_root / "run-status")
    logs_root = engine.paths.output_root / "logs" / "modules"
    state = engine.state_data() if hasattr(engine, "state_data") else {}
    active_key = (
        (str(state.get("module") or ""), str(state.get("submodule") or ""))
        if str(state.get("status") or "") in _ACTIVE else None
    )
    totals = {k: 0 for k in ("completed", "running", "blocked", "failed", "stopped", "in_progress", "pending", "not_applicable")}
    modules: List[Dict[str, Any]] = []
    for module in engine.modules():
        key = engine._module_key(module)
        items: List[Dict[str, Any]] = []
        for sub in engine.submodules(module):
            done = {
                agent: bool(engine._is_done(key, sub.stem, agent) or engine._is_done(key, sub.title, agent))
                for agent in steps
            }
            sub_runs = [r for r in runs if r["module"] == key and r["submodule"] in {sub.stem, sub.title}]
            last = sub_runs[0] if sub_runs else None
            active = active_key is not None and active_key[0] == key and active_key[1] in {sub.stem, sub.title}
            blocked = bool(hasattr(engine, "is_blocked_by_dependency") and engine.is_blocked_by_dependency(key, sub.stem))
            state_name = _submodule_state(done, sub.status != "NOT_APPLICABLE", last, active, blocked)
            totals[state_name] += 1
            items.append({
                "title": sub.title,
                "stem": sub.stem,
                "state": state_name,
                "steps": done,
                "runs": len(sub_runs),
                "last_run": last,
                "has_log": (logs_root / key / sub.stem / "submodule.log").is_file(),
                "note": sub.mock_reason or "",
            })
        modules.append({"title": module.title, "directory": key, "submodules": items})
    return {"generated_at": _now(), "steps": steps, "totals": totals, "modules": modules, "runs": runs}


def _has_activity(snapshot: Dict[str, Any]) -> bool:
    if snapshot.get("runs"):
        return True
    return any(any(s["steps"].values()) for m in snapshot.get("modules", []) for s in m["submodules"])


def archive_snapshot(engine: Any, output_root: Path, reason: str = "clean") -> Optional[Path]:
    """Persist the current traceability under output/logs/history. Returns the archive dir."""
    snapshot = build_snapshot(engine)
    if not _has_activity(snapshot):
        return None
    root = history_root(output_root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target, n = root / stamp, 1
    while target.exists():
        target, n = root / f"{stamp}-{n}", n + 1
    target.mkdir(parents=True)
    snapshot.update({"archive_id": target.name, "archived_at": _now(), "reason": reason})
    out = engine.paths.output_root
    for name, src in (("run-status", out / "run-status"), ("logs-modules", out / "logs" / "modules")):
        if src.is_dir():
            shutil.copytree(src, target / name, ignore=shutil.ignore_patterns("*.lock"))
    (target / SNAPSHOT_FILE).write_text(json.dumps(snapshot, indent=1, ensure_ascii=False), encoding="utf-8")
    return target


def list_archives(output_root: Path) -> List[Dict[str, Any]]:
    root = history_root(output_root)
    items: List[Dict[str, Any]] = []
    if not root.is_dir():
        return items
    for entry in root.iterdir():
        data = _read_json(entry / SNAPSHOT_FILE) if ARCHIVE_ID_RE.fullmatch(entry.name) else None
        if data:
            items.append({
                "archive_id": entry.name,
                "archived_at": data.get("archived_at"),
                "reason": data.get("reason") or "",
                "totals": data.get("totals") or {},
                "runs": len(data.get("runs") or []),
            })
    items.sort(key=lambda a: a["archive_id"], reverse=True)
    return items


def read_archive(output_root: Path, archive_id: str) -> Optional[Dict[str, Any]]:
    if not ARCHIVE_ID_RE.fullmatch(archive_id or ""):
        return None
    return _read_json(history_root(output_root) / archive_id / SNAPSHOT_FILE)


def _safe_child(root: Path, *parts: str) -> Optional[Path]:
    if any(not p or p in {".", ".."} or "/" in p or "\\" in p for p in parts):
        return None
    path = root.joinpath(*parts).resolve()
    return path if root.resolve() in path.parents and path.is_file() else None


def read_submodule_log(
    output_root: Path, module: str, submodule: str,
    archive_id: str = "", tail: int = 400,
) -> Optional[List[str]]:
    """Return the last lines of a submodule log, live or from an archive."""
    if archive_id:
        if not ARCHIVE_ID_RE.fullmatch(archive_id):
            return None
        root = history_root(output_root) / archive_id / "logs-modules"
    else:
        root = Path(output_root) / "logs" / "modules"
    path = _safe_child(root, module, submodule, "submodule.log")
    if path is None:
        return None
    tail = max(20, min(LOG_TAIL_MAX, tail))
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    return lines[-tail:]
