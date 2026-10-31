from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from typing import Mapping, Optional, Sequence, Union

PathLike = Union[str, os.PathLike[str]]

IS_WINDOWS = os.name == "nt"


def popen_detached(
    argv: Sequence[str],
    *,
    cwd: Optional[PathLike] = None,
    env: Optional[Mapping[str, str]] = None,
    stdout=None,
    stderr=None,
    stdin=None,
    text: Optional[bool] = None,
    bufsize: int = -1,
) -> subprocess.Popen:
    """Start a process in an isolated group/session where the platform supports it."""
    kwargs = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": dict(env) if env is not None else None,
        "stdout": stdout,
        "stderr": stderr,
        "stdin": stdin,
        "bufsize": bufsize,
    }
    if text is not None:
        kwargs["text"] = text
    if IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        kwargs["shell"] = True
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(list(argv), **kwargs)


def terminate_process_tree(proc: subprocess.Popen, *, timeout: float = 5.0) -> None:
    """Best-effort termination for a process and its children without leaking POSIX details."""
    if proc.poll() is not None:
        return
    if IS_WINDOWS:
        _terminate_windows_process_tree(proc, timeout=timeout)
        return
    _terminate_posix_process_group(proc, timeout=timeout)


def python_command(*args: str) -> list[str]:
    """Return a command that reuses the current Python interpreter."""
    return [sys.executable, *args]


def command_line_length(argv: Sequence[str]) -> int:
    # Conservative display-length estimate. subprocess handles final quoting.
    return sum(len(str(arg)) + 1 for arg in argv)


def command_length_warning(argv: Sequence[str]) -> str:
    if IS_WINDOWS and command_line_length(argv) >= 30000:
        return (
            "Windows command line is close to its length limit. "
            "If this command fails to start, reduce prompt/context size or use a runner mode that reads the prompt from stdin/file."
        )
    return ""


def _terminate_posix_process_group(proc: subprocess.Popen, *, timeout: float) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        proc.terminate()
    _wait_or_kill(proc, timeout=timeout)


def _terminate_windows_process_tree(proc: subprocess.Popen, *, timeout: float) -> None:
    try:
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    except (ValueError, OSError):
        try:
            proc.terminate()
        except OSError:
            return
    if _wait(proc, timeout=timeout):
        return
    subprocess.run(
        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def _wait_or_kill(proc: subprocess.Popen, *, timeout: float) -> None:
    if _wait(proc, timeout=timeout):
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _wait(proc: subprocess.Popen, *, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return True
        time.sleep(0.05)
    return proc.poll() is not None
