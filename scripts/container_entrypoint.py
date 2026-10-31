"""Prepare explicitly mounted SSH credentials before starting a container command."""

from __future__ import annotations

import os
import pwd
import shutil
import stat
import sys
from pathlib import Path


def _ignore_agent_sockets(directory: str, names: list[str]) -> list[str]:
    sockets = [name for name in names if stat.S_ISSOCK((Path(directory) / name).lstat().st_mode)]
    if sockets:
        print("SSH agent sockets cannot be copied; forward an agent using SSH_AUTH_SOCK if needed.", file=sys.stderr)
    return sockets


def prepare_ssh(home: Path, destination: Path | None = None) -> None:
    source = home / ".ssh-host"
    if not source.exists():
        return
    destination = destination or home / ".ssh"
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination.chmod(0o700)
    shutil.copytree(
        source, destination, dirs_exist_ok=True, copy_function=shutil.copyfile,
        ignore=_ignore_agent_sockets,
    )
    destination.chmod(0o700)
    for path in destination.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)


def recover_stale_dashboard_lock() -> None:
    from workspace_lock import recover_previous_instance_lock

    root = Path(os.environ.get("SEM_PROJECT_ROOT", "/app")) / "pre-migration"
    try:
        recovered = recover_previous_instance_lock(root, "dashboard")
    except OSError as exc:
        print(f"Could not check stale workspace lock: {exc}", file=sys.stderr)
        return
    if recovered:
        print(f"Recovered workspace lock left by the previous dashboard container (run {recovered.get('run_id')}).", file=sys.stderr)


def main() -> None:
    from container_user import select_runtime_user

    # Decide the user first so the SSH copy below is owned by whoever runs git.
    as_root = select_runtime_user()
    previous_umask = os.umask(0o077)
    try:
        prepare_ssh(Path.home())
        if as_root:
            # ssh resolves ~ from the passwd entry (/root), not from $HOME.
            prepare_ssh(Path.home(), Path(pwd.getpwuid(0).pw_dir) / ".ssh")
    except OSError as exc:
        print(f"Unable to prepare mounted SSH credentials: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    finally:
        os.umask(previous_umask)
    if len(sys.argv) < 2:
        print("No container command supplied.", file=sys.stderr)
        raise SystemExit(1)
    if any("dashboard_api.py" in arg for arg in sys.argv[1:]):
        # The dashboard is a singleton: locks left by its previous container are abandoned.
        os.environ["SEM_INSTANCE"] = "dashboard"
        recover_stale_dashboard_lock()
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
