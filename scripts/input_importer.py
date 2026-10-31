"""
input_importer.py — Safe import of legacy code (Git SSH) and archive files (ZIP).

Provides the common logic for importing inputs into the migration workspace:

  clone_repository(repo_url, branch, destination, workspace_root)
      Clone a Git repository via SSH.  Uses staging to prevent leaving partial
      state on failure.  The original destination is preserved if the clone fails.

  list_remote_branches(repo_url)
      List available remote branches via git ls-remote (no clone needed).

  import_archive(source_zip, destination, workspace_root)
      Extract a ZIP archive to destination.  Applies Zip Slip prevention, safe
      staging, and single-root normalisation (strips a single wrapper directory).
      The original destination is preserved if extraction fails.

All paths are resolved from workspace abstractions (MigrationPaths) by the
caller; this module only receives concrete resolved Path objects and never
hard-codes absolute paths itself.
"""

from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable, List, Optional

# ── Public exception ──────────────────────────────────────────────────────────

class InputImportError(RuntimeError):
    """Raised when an import operation fails.

    When raised the original destination directory is guaranteed to be
    unchanged (either not yet touched, or restored from backup).
    """


# ── Git operations ────────────────────────────────────────────────────────────

def _git_env() -> dict:
    """Build subprocess env for git SSH operations.

    The container entrypoint prepares mounted files with safe ownership and
    permissions, so SSH can use its normal configuration and identity selection.
    The caller can always override by setting GIT_SSH_COMMAND in the environment.
    """
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o StrictHostKeyChecking=accept-new -o BatchMode=yes -o ConnectTimeout=15")
    return env


def list_remote_branches(repo_url: str, timeout: int = 30) -> List[str]:
    """Return remote branch names via git ls-remote without cloning.

    Raises InputImportError on authentication failure, missing repository, or
    any other git error.
    """
    _validate_ssh_url(repo_url)
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--heads", repo_url],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_git_env(),
        )
    except FileNotFoundError:
        raise InputImportError("git is not installed or not in PATH.")
    except subprocess.TimeoutExpired:
        raise InputImportError("Unable to retrieve branches: connection timed out. Check server DNS, VPN and SSH port access.")

    if result.returncode != 0:
        err = (result.stderr or "").strip()
        _raise_git_error("Unable to retrieve branches", err)

    branches: List[str] = []
    for line in result.stdout.splitlines():
        if "\t" in line:
            ref = line.split("\t", 1)[1].strip()
            if ref.startswith("refs/heads/"):
                branches.append(ref[len("refs/heads/"):])
    return branches


def clone_repository(
    repo_url: str,
    branch: str,
    destination: Path,
    workspace_root: Path,
    timeout: int = 300,
    progress_callback: Optional[Callable[[str, int], None]] = None,
) -> None:
    """Clone a Git repository via SSH to destination.

    Strategy:
      1. Clone into a staging directory inside workspace_root.
      2. If destination already exists, rename it to a backup.
      3. Move staging to destination.
      4. On any error: restore backup and remove staging.
    """
    _validate_ssh_url(repo_url)
    staging_parent = workspace_root / ".sem-staging"
    staging_parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="clone-", dir=staging_parent))

    try:
        cmd = ["git", "clone", "--progress", "--depth", "1"]
        if branch:
            cmd += ["--branch", branch]
        cmd += [repo_url, str(staging)]

        try:
            if progress_callback:
                result = _clone_with_progress(cmd, timeout, progress_callback)
            else:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=timeout, env=_git_env(),
                )
        except FileNotFoundError:
            raise InputImportError("git is not installed or not in PATH.")
        except subprocess.TimeoutExpired:
            raise InputImportError("Clone failed: connection timed out.")

        if result.returncode != 0:
            err = (result.stderr or "").strip()
            _raise_git_error("Clone failed", err)

        _replace_destination(staging, destination)
        staging = destination  # Staging was moved; don't remove it in finally.

    except InputImportError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise InputImportError(f"Clone failed: {exc}") from exc
    finally:
        # Remove staging only if it still exists (not moved to destination).
        if staging.exists() and staging != destination:
            shutil.rmtree(staging, ignore_errors=True)
        _cleanup_staging_parent(staging_parent)


def _clone_with_progress(
    command: List[str], timeout: int, progress: Callable[[str, int], None],
) -> subprocess.CompletedProcess[str]:
    events: queue.Queue[Optional[str]] = queue.Queue()
    env = _git_env()
    env["LC_ALL"] = "C"
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env) as process:
        assert process.stderr is not None

        def read_progress() -> None:
            try:
                for line in process.stderr:
                    events.put(line)
            finally:
                events.put(None)

        reader = threading.Thread(target=read_progress, daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        lines: List[str] = []
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    line = events.get(timeout=remaining)
                except queue.Empty:
                    raise subprocess.TimeoutExpired(command, timeout) from None
                if line is None:
                    break
                lines = (lines + [line])[-200:]
                match = re.search(r"(Counting objects|Receiving objects|Resolving deltas|Updating files|Checking out files):\s+(\d+)%", line)
                if match:
                    phase, value = match.group(1), int(match.group(2))
                    ranges = {"Counting objects": (0, 5), "Receiving objects": (5, 65), "Resolving deltas": (70, 15)}
                    start, span = ranges.get(phase, (85, 15))
                    progress(f"Cloning: {phase} ({value}%)", start + value * span // 100)
            returncode = process.wait(timeout=max(0.01, deadline - time.monotonic()))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            reader.join()
        return subprocess.CompletedProcess(command, returncode, "", "".join(lines))


# ── ZIP operations ────────────────────────────────────────────────────────────

def import_archive(
    source: Path,
    destination: Path,
    workspace_root: Path,
) -> None:
    """Extract a ZIP archive to destination.

    Strategy:
      1. Validate and extract to a staging directory.
      2. Apply single-root normalization (strip wrapper directory when the ZIP
         contains exactly one top-level directory).
      3. If destination exists, rename it to backup.
      4. Move normalized staging to destination.
      5. On any error: restore backup and remove staging.

    none.db handling: after a successful import the none.db sentinel is
    replaced by the real content that was extracted.  If the import fails the
    original content (including none.db) is preserved.
    """
    if not source.is_file():
        raise InputImportError(f"Archive not found: {source}")
    if source.suffix.lower() != ".zip":
        raise InputImportError("Only .zip archives are supported.")

    staging_parent = workspace_root / ".sem-staging"
    staging_parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="extract-", dir=staging_parent))

    try:
        _extract_zip_safe(source, staging)
        normalized = _normalize_single_root(staging)
        _replace_destination(normalized, destination)
        # normalized was moved; the outer staging is now empty or gone.

    except InputImportError:
        raise
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        raise InputImportError(f"Archive extraction failed: {exc}") from exc
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        _cleanup_staging_parent(staging_parent)


# ── Internal helpers ──────────────────────────────────────────────────────────

def _validate_ssh_url(url: str) -> None:
    url = url.strip()
    if not url:
        raise InputImportError("Git repository URL is required.")
    # Accept: git@host:org/repo.git  or  ssh://git@host/org/repo.git
    if not (re.match(r"^git@[^:]+:[^/\s]", url) or url.startswith("ssh://")):
        raise InputImportError(
            "Only SSH URLs are accepted (e.g. git@github.com:org/repo.git)."
        )


def _raise_git_error(prefix: str, stderr: str) -> None:
    lower = stderr.lower()
    if "permission denied" in lower or "publickey" in lower:
        raise InputImportError(
            "SSH authentication failed. Configure an SSH key or agent for the server/container "
            "and grant that key access to the repository."
        )
    if "repository not found" in lower or "does not appear to be a git repository" in lower:
        raise InputImportError("Repository not found.")
    if "could not read username" in lower:
        raise InputImportError("SSH authentication failed.")
    if "branch" in lower and "not found" in lower:
        raise InputImportError("Branch not found.")
    if "destination is not writable" in lower:
        raise InputImportError("Destination is not writable.")
    raise InputImportError(f"{prefix}: {stderr or 'unknown error'}")


def _extract_zip_safe(source: Path, staging: Path) -> None:
    """Extract ZIP to staging with Zip Slip and symlink prevention."""
    try:
        with zipfile.ZipFile(source, "r") as zf:
            staging_resolved = staging.resolve()
            for info in zf.infolist():
                # Reject absolute paths
                if os.path.isabs(info.filename):
                    raise InputImportError(
                        f"ZIP contains absolute path: {info.filename!r}"
                    )
                # Zip Slip: check resolved target stays under staging
                target = (staging / info.filename).resolve()
                try:
                    target.relative_to(staging_resolved)
                except ValueError:
                    raise InputImportError(
                        f"Zip Slip detected: {info.filename!r} would escape destination."
                    )
                # Reject symlinks (Unix external_attr upper 16 bits == 0xA000)
                if not info.is_dir():
                    unix_mode = (info.external_attr >> 16) & 0xFFFF
                    if unix_mode != 0 and (unix_mode & 0xF000) == 0xA000:
                        raise InputImportError(
                            f"ZIP contains symlink {info.filename!r}; symlinks are not permitted."
                        )
            zf.extractall(staging)
    except zipfile.BadZipFile as exc:
        raise InputImportError(f"Invalid ZIP archive: {exc}") from exc


def _normalize_single_root(staging: Path) -> Path:
    """If staging contains exactly one directory (and nothing else), return it.
    Otherwise return staging unchanged.

    This strips the common 'wrapper directory' pattern:
      doc.zip
        doc/
          file.md   →  staging/file.md
    """
    entries = list(staging.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return staging


def _replace_destination(source: Path, destination: Path) -> None:
    """Atomically replace destination with source.

    If destination already exists it is backed up first so we can restore it
    if the move fails.  On success the backup is removed.
    """
    backup: Optional[Path] = None
    if destination.exists():
        backup = destination.with_name(destination.name + ".__sem_backup")
        destination.rename(backup)

    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(destination))
    except BaseException:
        # Restore backup if available
        if backup is not None and backup.exists() and not destination.exists():
            try:
                backup.rename(destination)
            except OSError:
                pass
        raise

    if backup is not None and backup.exists():
        shutil.rmtree(backup, ignore_errors=True)


def _cleanup_staging_parent(staging_parent: Path) -> None:
    """Remove staging parent directory if it is now empty."""
    try:
        if staging_parent.exists() and not any(staging_parent.iterdir()):
            staging_parent.rmdir()
    except OSError:
        pass
