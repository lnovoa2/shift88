"""SQLite store (shift88.db) for the configuration persisted from the UI.

The database is the source of truth for the values the dashboard edits. The
application reads them from here, not from project.config.json,
runtime.config.yaml or providers.json. Those files keep only the static
configuration; the UI-managed paths listed below are imported once from them
(first access, idempotent) and ignored afterwards.

Namespaces:
  * ``project`` - UI-managed paths of project.config.json (``PROJECT_KEYS``);
  * ``runtime`` - UI-managed paths of runtime.config.yaml (``RUNTIME_KEYS``);
  * ``llm``     - provider credentials and settings (secret).

Input and output artefacts are not stored here.
"""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from error_groups import BEST_EFFORT

DB_ENV = "SHIFT88_DB"
DB_NAME = "shift88.db"
NS_PROJECT, NS_RUNTIME, NS_LLM = "project", "runtime", "llm"

PROJECT_KEYS = (
    "project.name", "project.slug",
    "target_stack.active", "target_stack.active_app", "target_stack.deployment",
    "frontend.style",
    "agents.models", "agents.runners", "agents.providers",
    "output_layout", "source",
)
def strip_ui_keys(data: Dict[str, Any]) -> Dict[str, Any]:
    """Copy of a project config without the UI-managed values (they live only in the DB)."""
    out = copy.deepcopy(data)
    for key in PROJECT_KEYS:
        parts = key.split(".")
        node: Any = out
        for part in parts[:-1]:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict):
            node.pop(parts[-1], None)
    if isinstance(out.get("target_stack"), dict) is False and "target_stack" in out:
        out["target_stack"] = {}
    return out


RUNTIME_KEYS = ("output.git.repository",)
LLM_SETTINGS_KEY = "settings"
HISTORY_LIMIT = 50

_LOCK = threading.RLock()
_IMPORTED: set = set()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    ns TEXT NOT NULL,
    path TEXT NOT NULL,
    value TEXT NOT NULL,
    secret INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (ns, path)
);
CREATE TABLE IF NOT EXISTS settings_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ns TEXT NOT NULL,
    path TEXT NOT NULL,
    value TEXT NOT NULL,
    secret INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def db_path(root: Path) -> Path:
    raw = os.environ.get(DB_ENV, "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_absolute() else Path(root) / p
    return Path(root) / "output" / "config" / DB_NAME


def _connect(root: Path) -> sqlite3.Connection:
    path = db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    conn.executescript(_SCHEMA)
    if new:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Raw key/value access ────────────────────────────────────────────────────

_MISSING = object()


def _readable(root: Path, ns: str) -> bool:
    """Reads never create the database; without one the file values still apply."""
    if db_path(root).is_file():
        ensure_imported(root)
        return True
    if ns == NS_LLM and _llm_file(Path(root)).is_file():
        ensure_imported(root)  # credentials moved into the database on first use
        return True
    return False


def get_setting(root: Path, ns: str, path: str, default: Any = None) -> Any:
    if not _readable(root, ns):
        return default
    return _get(root, ns, path, default)


def _get(root: Path, ns: str, path: str, default: Any = None) -> Any:
    with _LOCK, _connect(root) as conn:
        row = conn.execute("SELECT value FROM settings WHERE ns=? AND path=?", (ns, path)).fetchone()
    return json.loads(row[0]) if row else default


def all_settings(root: Path, ns: str) -> Dict[str, Any]:
    return _all(root, ns) if _readable(root, ns) else {}


def _all(root: Path, ns: str) -> Dict[str, Any]:
    with _LOCK, _connect(root) as conn:
        rows = conn.execute("SELECT path, value FROM settings WHERE ns=?", (ns,)).fetchall()
    return {p: json.loads(v) for p, v in rows}


def set_settings(root: Path, ns: str, values: Dict[str, Any], *, secret: bool = False) -> None:
    ensure_imported(root)
    _set(root, ns, values, secret=secret)


def _set(root: Path, ns: str, values: Dict[str, Any], *, secret: bool = False) -> None:
    with _LOCK, _connect(root) as conn:
        for path, value in values.items():
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
            row = conn.execute("SELECT value FROM settings WHERE ns=? AND path=?", (ns, path)).fetchone()
            if row and row[0] == encoded:
                continue
            conn.execute(
                "INSERT INTO settings(ns, path, value, secret, updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(ns, path) DO UPDATE SET value=excluded.value, secret=excluded.secret, "
                "updated_at=excluded.updated_at",
                (ns, path, encoded, int(secret), _now()),
            )
            conn.execute(
                "INSERT INTO settings_history(ns, path, value, secret, updated_at) VALUES(?,?,?,?,?)",
                (ns, path, "<secret>" if secret else encoded, int(secret), _now()),
            )
            conn.execute(
                "DELETE FROM settings_history WHERE ns=? AND path=? AND id NOT IN "
                "(SELECT id FROM settings_history WHERE ns=? AND path=? ORDER BY id DESC LIMIT ?)",
                (ns, path, ns, path, HISTORY_LIMIT),
            )


def delete_settings(root: Path, ns: str, paths: Iterable[str]) -> None:
    ensure_imported(root)
    with _LOCK, _connect(root) as conn:
        for path in paths:
            conn.execute("DELETE FROM settings WHERE ns=? AND path=?", (ns, path))


# ── Nested-path helpers ─────────────────────────────────────────────────────

def _nested_get(data: Any, dotted: str) -> Any:
    cur = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


def _nested_set(data: Dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    cur = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = cur[part] = {}
        cur = nxt
    cur[parts[-1]] = value


def _overlay(base: Dict[str, Any], values: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base) if isinstance(base, dict) else {}
    for dotted, value in values.items():
        _nested_set(merged, dotted, value)
    return merged


# ── One-time import of the values previously kept in files ─────────────────

def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_yaml(path: Path) -> Dict[str, Any]:
    try:
        import yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except BEST_EFFORT:  # noqa: BLE001 - a broken file must not block the app
        return {}
    return data if isinstance(data, dict) else {}


def _llm_file(root: Path) -> Path:
    raw = os.environ.get("SEM_LLM_SETTINGS_DIR", "").strip()
    base = (Path(raw) if Path(raw).is_absolute() else Path(root) / raw) if raw else Path(root) / "output" / "config" / "llm"
    return base / "providers.json"


def _runtime_file(root: Path) -> Path:
    raw = os.environ.get("SEM_RUNTIME_CONFIG", "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else Path(root) / p
    return Path(root) / "orchestration" / "runtime.config.yaml"


def ensure_imported(root: Path) -> None:
    """Import the UI-managed values still living in files, once per database."""
    key = str(db_path(root))
    if key in _IMPORTED:
        return
    with _LOCK:
        if key in _IMPORTED:
            return
        with _connect(root) as conn:
            done = conn.execute("SELECT 1 FROM meta WHERE key='legacy_import'").fetchone()
        if not done:
            _import_legacy(Path(root))
            with _connect(root) as conn:
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('legacy_import', ?)", (_now(),))
        _IMPORTED.add(key)


def _import_missing(root: Path, ns: str, found: Dict[str, Any]) -> None:
    _set(root, ns, {k: v for k, v in found.items() if _get(root, ns, k, _MISSING) is _MISSING})


def _import_legacy(root: Path) -> None:
    project = _read_json(root / "project.config.json")
    _import_missing(root, NS_PROJECT, {k: v for k in PROJECT_KEYS if (v := _nested_get(project, k)) is not _MISSING})
    runtime = _read_yaml(_runtime_file(root))
    _import_missing(root, NS_RUNTIME, {k: v for k in RUNTIME_KEYS if (v := _nested_get(runtime, k)) is not _MISSING})
    llm_file = _llm_file(root)
    llm = _read_json(llm_file)
    if llm and _get(root, NS_LLM, LLM_SETTINGS_KEY, _MISSING) is _MISSING:
        _set(root, NS_LLM, {LLM_SETTINGS_KEY: llm}, secret=True)
    if llm_file.is_file() and _get(root, NS_LLM, LLM_SETTINGS_KEY, _MISSING) is not _MISSING:
        try:
            llm_file.unlink()  # credentials now live only in the database
        except OSError:
            pass


# ── project.config.json / runtime.config.yaml with the DB overlay ──────────

def load_project_config(root: Path, base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """project.config.json content with the UI-managed values taken from the DB."""
    root = Path(root)
    if base is None:
        base = _read_json(root / "project.config.json")
    try:
        values = all_settings(root, NS_PROJECT)
    except sqlite3.Error:
        return base
    return _overlay(base, values) if values else base


def save_project_config(root: Path, data: Dict[str, Any]) -> None:
    """Persist the UI-managed paths of ``data`` in the DB (the file is not rewritten)."""
    root = Path(root)
    ensure_imported(root)
    present = {k: v for k in PROJECT_KEYS if (v := _nested_get(data, k)) is not _MISSING}
    _set(root, NS_PROJECT, present)
    delete_settings(root, NS_PROJECT, [k for k in PROJECT_KEYS if k not in present])


def apply_runtime_overlay(root: Path, raw: Dict[str, Any]) -> Dict[str, Any]:
    root = Path(root)
    try:
        values = all_settings(root, NS_RUNTIME)
    except sqlite3.Error:
        return raw
    return _overlay(raw, values) if values else raw


def save_runtime_values(root: Path, values: Dict[str, Any]) -> None:
    set_settings(Path(root), NS_RUNTIME, values)


def history(root: Path, ns: str, path: str, limit: int = 10) -> list:
    with _LOCK, _connect(root) as conn:
        rows = conn.execute(
            "SELECT value, updated_at FROM settings_history WHERE ns=? AND path=? ORDER BY id DESC LIMIT ?",
            (ns, path, limit),
        ).fetchall()
    return [{"value": v, "updated_at": u} for v, u in rows]
