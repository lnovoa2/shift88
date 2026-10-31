"""Shared exclusive workspace lock for migration runs and workspace cleanup.

The lock is a single JSON file at ``<pre_migration_root>/.sem-workspace.lock``
created atomically with ``O_CREAT | O_EXCL``. Each holder writes a unique
token and only ever removes a file that still carries its own token. Locks are
never stolen automatically: an abandoned lock (owner crashed / container
killed) must be removed explicitly with :func:`recover_abandoned_workspace_lock`,
which only succeeds when the owner is provably dead on this very host/container
or when the operator explicitly forces it for a confirmed token.
"""
from __future__ import annotations

import json
import os
import socket
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

LOCK_FILENAME = ".sem-workspace.lock"

__all__ = [
    "LOCK_FILENAME", "WorkspaceLock", "WorkspaceLockBusy", "WorkspaceLockCorrupt", "WorkspaceLockError",
    "acquire_workspace_lock", "describe_workspace_lock_owner", "read_workspace_lock",
    "recover_abandoned_workspace_lock", "recover_previous_instance_lock", "workspace_lock_path",
]


class WorkspaceLockError(RuntimeError):
    def __init__(self, message: str, owner: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.owner: Dict[str, Any] = dict(owner or {})


class WorkspaceLockBusy(WorkspaceLockError):
    """Raised when another holder owns the workspace lock."""


class WorkspaceLockCorrupt(WorkspaceLockError):
    """Raised when a lock file exists but cannot be read or parsed (fail closed)."""


def workspace_lock_path(pre_migration_root: Path) -> Path:
    return Path(pre_migration_root) / LOCK_FILENAME


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _pid_namespace() -> str:
    try:
        return str(os.stat("/proc/self/ns/pid").st_ino)
    except OSError:
        return ""


def _process_start_time(pid: int) -> str:
    stat = _read_text(f"/proc/{pid}/stat")
    if not stat or ")" not in stat:
        return ""
    fields = stat.rsplit(")", 1)[1].split()
    # Field 22 (starttime) is index 19 after the "pid (comm)" prefix.
    return fields[19] if len(fields) > 19 else ""


def _identity() -> Dict[str, str]:
    return {
        "hostname": socket.gethostname(),
        "boot_id": _read_text("/proc/sys/kernel/random/boot_id"),
        "pid_namespace": _pid_namespace(),
        "container_name": os.environ.get("SEM_DOCKER_CONTAINER_NAME", ""),
        "instance": os.environ.get("SEM_INSTANCE", ""),
    }


def _user() -> str:
    return os.environ.get("USER") or os.environ.get("USERNAME") or str(os.getuid())


def read_workspace_lock(pre_migration_root: Path) -> Optional[Dict[str, Any]]:
    """Return the lock owner payload, or ``None`` if no lock exists.

    Raises :class:`WorkspaceLockCorrupt` when a lock file exists but is
    unreadable, malformed or has no token: callers must treat it as held.
    """
    path = workspace_lock_path(pre_migration_root)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkspaceLockCorrupt(f"Workspace lock {path} is unreadable: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WorkspaceLockCorrupt(f"Workspace lock {path} is malformed: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("token"), str) or not data["token"]:
        raise WorkspaceLockCorrupt(f"Workspace lock {path} has no owner token.")
    return data


def describe_workspace_lock_owner(owner: Optional[Mapping[str, Any]]) -> str:
    if not owner:
        return "workspace lock owner is unknown (lock file unreadable)"
    parts = [f"purpose={owner.get('purpose') or '?'}"]
    for key in ("run_id", "module", "submodule", "user", "pid", "hostname", "container_name", "created_at", "token"):
        value = owner.get(key)
        if value not in (None, ""):
            parts.append(f"{key}={value}")
    return " ".join(parts)


class WorkspaceLock:
    """Handle for an acquired lock. Releasing only removes the file if it is still ours."""

    def __init__(self, path: Path, token: str, owner: Dict[str, Any]) -> None:
        self.path = path
        self.token = token
        self.owner = owner
        self.released = False

    def is_held(self) -> bool:
        try:
            current = read_workspace_lock(self.path.parent)
        except WorkspaceLockCorrupt:
            return False
        return current is not None and current.get("token") == self.token

    def release(self) -> bool:
        if self.released:
            return False
        self.released = True
        if not self.is_held():
            return False
        try:
            self.path.unlink()
        except FileNotFoundError:
            return False
        return True

    def __enter__(self) -> "WorkspaceLock":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


def acquire_workspace_lock(
    pre_migration_root: Path, purpose: str, details: Optional[Mapping[str, Any]] = None
) -> WorkspaceLock:
    """Atomically create the lock or raise :class:`WorkspaceLockBusy`. Never steals."""
    path = workspace_lock_path(pre_migration_root)
    token = uuid.uuid4().hex
    pid = os.getpid()
    owner: Dict[str, Any] = {
        **dict(details or {}),
        "purpose": purpose,
        "token": token,
        "pid": pid,
        "pid_start_time": _process_start_time(pid),
        "user": _user(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        **_identity(),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WorkspaceLockError(f"Cannot create workspace lock {path}: {exc}") from exc
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        try:
            existing = read_workspace_lock(pre_migration_root) or {}
            detail = describe_workspace_lock_owner(existing)
        except WorkspaceLockCorrupt as exc:
            existing, detail = {}, str(exc)
        raise WorkspaceLockBusy(
            f"Workspace is locked ({detail}). "
            f"If the owner is gone, recover it explicitly; lock file: {path}",
            existing,
        ) from None
    except OSError as exc:
        raise WorkspaceLockError(f"Cannot create workspace lock {path}: {exc}") from exc
    try:
        os.write(fd, (json.dumps(owner, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except BaseException:
        os.close(fd)
        path.unlink(missing_ok=True)
        raise
    os.close(fd)
    try:
        os.chmod(path, 0o666)
    except PermissionError:
        pass
    return WorkspaceLock(path, token, owner)


def _owner_liveness(owner: Mapping[str, Any]) -> str:
    """Return ``"dead"``, ``"alive"`` or ``"unknown"`` for the lock owner as seen from here.

    Only owners recorded in this same host/container (hostname, boot id and PID
    namespace) can be judged; anything else is ``"unknown"``.
    """
    here = _identity()
    if not owner.get("hostname") or owner.get("hostname") != here["hostname"]:
        return "unknown"
    if owner.get("boot_id") and here["boot_id"] and owner["boot_id"] != here["boot_id"]:
        return "dead"
    if owner.get("boot_id") != here["boot_id"] or owner.get("pid_namespace") != here["pid_namespace"]:
        return "unknown"
    try:
        pid = int(owner.get("pid") or 0)
    except (TypeError, ValueError):
        return "unknown"
    if pid <= 0:
        return "unknown"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "alive"
    recorded_start = str(owner.get("pid_start_time") or "")
    if recorded_start and _process_start_time(pid) not in ("", recorded_start):
        return "dead"
    return "alive"


def recover_abandoned_workspace_lock(pre_migration_root: Path, token: str, *, force: bool = False) -> Dict[str, Any]:
    """Remove an abandoned lock identified by *token*; return the removed owner payload.

    * An owner that is alive in this same host/container is always refused,
      even with *force*.
    * An owner provably dead here (same hostname, boot id and PID namespace)
      is removed without *force*.
    * An owner whose liveness cannot be checked from here (other container or
      host) requires *force*: explicit operator confirmation that it is gone.

    Always bound to the exact token, so a newer lock is never removed.
    """
    path = workspace_lock_path(pre_migration_root)
    owner = read_workspace_lock(pre_migration_root)
    if owner is None:
        raise WorkspaceLockError(f"No workspace lock exists at {path}.")
    if not token or owner.get("token") != token:
        raise WorkspaceLockError(
            f"Workspace lock token mismatch; current lock: {describe_workspace_lock_owner(owner)}", owner
        )
    liveness = _owner_liveness(owner)
    if liveness == "alive":
        raise WorkspaceLockError(
            f"Workspace lock owner is still running ({describe_workspace_lock_owner(owner)}); "
            "stop it instead of removing its lock.",
            owner,
        )
    if liveness == "unknown" and not force:
        raise WorkspaceLockError(
            "Cannot prove the workspace lock owner is gone from this host/container "
            f"({describe_workspace_lock_owner(owner)}). Verify the owning run/container is stopped "
            "and retry with --force for this token.",
            owner,
        )
    # Move the file aside first so a lock re-created concurrently is never deleted.
    aside = path.with_name(f"{path.name}.recover-{uuid.uuid4().hex}")
    try:
        os.rename(path, aside)
    except FileNotFoundError:
        raise WorkspaceLockError("Workspace lock disappeared during recovery.", owner) from None
    moved: Dict[str, Any] = {}
    try:
        moved = json.loads(aside.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    if not isinstance(moved, dict) or moved.get("token") != token:
        try:
            os.link(aside, path)
        except FileExistsError:
            pass
        aside.unlink(missing_ok=True)
        raise WorkspaceLockError("Workspace lock changed during recovery; nothing removed.", moved if isinstance(moved, dict) else {})
    aside.unlink(missing_ok=True)
    return moved


def recover_previous_instance_lock(pre_migration_root: Path, instance: str) -> Optional[Dict[str, Any]]:
    """Remove a lock left by a previous incarnation of a singleton service (e.g. the dashboard).

    Recreating a container changes its hostname, so the owner cannot be proven dead
    the usual way. A singleton service that has just started knows its previous
    incarnation is gone: any lock tagged with the same *instance* but a different
    hostname is abandoned. Locks from other instances (CLI containers) are untouched.
    """
    if not instance:
        return None
    try:
        owner = read_workspace_lock(pre_migration_root)
    except WorkspaceLockCorrupt:
        return None
    if not owner or owner.get("instance") != instance or owner.get("hostname") == socket.gethostname():
        return None
    try:
        return recover_abandoned_workspace_lock(pre_migration_root, str(owner["token"]), force=True)
    except WorkspaceLockError:
        return None
