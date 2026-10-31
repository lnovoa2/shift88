"""Choose the Linux user the container runs as.

The image runs as ``sem`` (uid 1000). Some hosts expose bind mounts that uid
1000 cannot write: Rancher Desktop on Windows mounts Windows folders through
WSL drvfs as ``root:root 755`` and ignores chown/chmod. Compose therefore
starts the container as root and the entrypoint decides once:

* every mounted data folder writable by ``sem`` -> drop to ``sem`` (default);
* otherwise -> keep root, because nothing inside the container can fix the
  ownership of those mounts.

The decision is recorded in ``RUNTIME_USER_FILE`` so commands started later
with ``docker exec`` (which bypass the entrypoint and default to root) can
switch to the same user before touching any file.
"""

from __future__ import annotations

import os
import pwd
import sys
import tempfile
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

RUNTIME_USER = "sem"
RUNTIME_USER_FILE = Path("/tmp/.sem-runtime-user")

# Container paths that may be bind mounts (see deployment/docker-compose.yml).
_ROUTE_ENV = (
    "SEM_LEGACY_CODE_ROOT",
    "SEM_GENERATED_CODE_ROOT",
    "SEM_LEGACY_GRAPH_ROOT",
    "SEM_TARGET_GRAPH_ROOT",
)


def data_roots(project_root: Optional[Path] = None) -> List[Path]:
    """Mounted folders the tool writes to, existing ones only, without duplicates."""
    root = project_root or Path(os.environ.get("SEM_PROJECT_ROOT", "/app"))
    candidates = [
        root / "input",
        root / "input" / "code",
        root / "input" / "db",
        root / "input" / "documentation",
        root / "output",
        root / "output" / "generated",
        root / "state",
        root / "pre-migration",
        root / "pre-migration" / "codegraph" / "legacy",
        root / "pre-migration" / "codegraph" / "target",
    ]
    candidates += [Path(value) for name in _ROUTE_ENV if (value := os.environ.get(name, "").strip())]
    return [path for path in dict.fromkeys(candidates) if path.is_dir()]


def unwritable_for(uid: int, gid: int, paths: Iterable[Path]) -> List[Path]:
    """Return the folders where *uid*:*gid* cannot create a file.

    Probed for real in a forked child that switches user, because ownership and
    mode bits do not tell the truth on drvfs/9p/SMB mounts.
    """
    blocked: List[Path] = []
    for path in paths:
        pid = os.fork()
        if pid == 0:  # child
            try:
                if os.getuid() != uid:
                    os.setgroups([])
                    os.setgid(gid)
                    os.setuid(uid)
                fd, name = tempfile.mkstemp(prefix=".sem-write-probe-", dir=str(path))
                os.close(fd)
                os.unlink(name)
                os._exit(0)
            except BaseException:  # noqa: BLE001 - any failure means "not writable"
                os._exit(1)
        _, status = os.waitpid(pid, 0)
        if os.waitstatus_to_exitcode(status) != 0:
            blocked.append(path)
    return blocked


def drop_privileges(user: pwd.struct_passwd) -> None:
    """Switch the current process to *user* for good (root only)."""
    os.setgroups(os.getgrouplist(user.pw_name, user.pw_gid))
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    if os.environ.get("HOME") in (None, "", "/root"):
        os.environ["HOME"] = user.pw_dir


def _record(uid: int, gid: int) -> None:
    try:
        RUNTIME_USER_FILE.write_text(f"{uid}:{gid}\n", encoding="utf-8")
        RUNTIME_USER_FILE.chmod(0o644)
    except OSError as exc:
        print(f"Could not record the runtime user: {exc}", file=sys.stderr)


def _recorded() -> Optional[Tuple[int, int]]:
    try:
        uid, gid = RUNTIME_USER_FILE.read_text(encoding="utf-8").strip().split(":")
        return int(uid), int(gid)
    except (OSError, ValueError):
        return None


def select_runtime_user() -> bool:
    """Entrypoint step. Returns True when the container keeps running as root."""
    if os.getuid() != 0:
        return False  # started as a non-root user (image default, Kubernetes): nothing to decide
    try:
        user = pwd.getpwnam(RUNTIME_USER)
    except KeyError:
        return True
    blocked = unwritable_for(user.pw_uid, user.pw_gid, data_roots())
    if blocked:
        _record(0, 0)
        print(
            f"Mounted folders are not writable by {RUNTIME_USER} (uid {user.pw_uid}): "
            + ", ".join(str(path) for path in blocked)
            + ". This is expected with Rancher Desktop/WSL mounts of Windows folders; running as root.",
            file=sys.stderr,
        )
        return True
    _record(user.pw_uid, user.pw_gid)
    drop_privileges(user)
    return False


def follow_recorded_user() -> None:
    """For commands entered with ``docker exec``: run as the entrypoint's user."""
    if os.getuid() != 0 or not os.environ.get("SEM_IN_CONTAINER"):
        return
    recorded = _recorded()
    if recorded is None:
        return
    if recorded[0] == 0:
        return
    try:
        drop_privileges(pwd.getpwuid(recorded[0]))
    except (KeyError, OSError) as exc:
        print(f"Could not switch to uid {recorded[0]}: {exc}", file=sys.stderr)
