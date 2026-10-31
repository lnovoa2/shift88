"""
output_git.py — Incremental publication of the output tree to a destination Git repo.

When ``output.git.enabled`` is true in runtime.config.yaml, ``output/`` itself
becomes the working tree of the destination repository's migration branch:

  * validate SSH access before the migration starts (no key material is stored);
  * attach ``output/`` to the destination repo (git init + remote + fetch —
    existing files are never copied, moved or overwritten anywhere);
  * create or reuse a single branch ``feature/sem_<slug>``;
  * commit once per completed submodule (``migration: <submodule>``), plus
    ``refactor: ...`` and ``todo: ...`` phases, always on the same branch;
  * everything inside ``output/`` is published, except what the destination
    ``.gitignore`` excludes (node_modules, dist, build, target, .migration-state);
  * push after every commit when ``push`` is enabled;
  * never write to ``main`` / ``master`` / ``develop``;
  * keep a pending-publication marker so a failed commit/push can be retried
    without re-running the (expensive) AI migration.

SECURITY: private SSH keys are never written to config, logs, artifacts or the
destination repository. Credentials come from the execution environment / SSH
agent only. Remote URLs are masked in log output.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

PROTECTED_BRANCHES = {"main", "master", "develop"}
BRANCH_PREFIX = "feature/sem_"
_MAX_BRANCH_LEN = 200

_MIGRATION_GITIGNORE = """\
# Node dependencies
node_modules/

# Build output
dist/
build/
target/

# Herramienta internal state (not migrated code)
.migration-state/

# Tool credentials/config (never published); anchored so source packages named config stay versioned
/config/

# OS / IDE
.DS_Store
Thumbs.db
*.class
"""


def _anchor_legacy_config_ignore(text: str) -> str:
    """Rewrite the legacy unanchored ``config/`` rule, which also hid Java ``config`` packages."""
    lines = text.splitlines()
    if "config/" not in lines:
        return text
    fixed = "\n".join("/config/" if line == "config/" else line for line in lines)
    return fixed + ("\n" if text.endswith("\n") else "")


class OutputGitError(RuntimeError):
    """Raised when a Git operation against the destination repository fails."""


@dataclass
class GitCommitResult:
    committed: bool
    pushed: bool
    commit_sha: str = ""
    branch: str = ""
    skipped_reason: str = ""


def normalize_branch_component(value: str) -> str:
    """Normalise an application name into a Git-branch-safe component.

    Lowercases, replaces runs of invalid characters with a single dash, and strips
    leading/trailing separators. Falls back to ``app`` when nothing remains.
    """
    text = str(value or "").strip().lower()
    text = text.replace("_", "-")
    text = re.sub(r"[^a-z0-9.-]+", "-", text)
    text = re.sub(r"-{2,}", "-", text)
    text = text.strip("-.")
    text = re.sub(r"\.{2,}", ".", text)
    if text.endswith(".lock"):
        text = text[: -len(".lock")].rstrip("-.")
    return text or "app"


def derive_branch_name(application_name: str) -> str:
    """Return ``herramienta-migracion-<normalised-application-name>``."""
    component = normalize_branch_component(application_name)
    branch = f"{BRANCH_PREFIX}{component}"
    return branch[:_MAX_BRANCH_LEN].rstrip("-.")


def mask_repository(url: str) -> str:
    """Mask any user/credential portion of a repo URL for safe logging."""
    text = str(url or "")
    text = re.sub(r"://[^/@]+@", "://***@", text)
    return text


class OutputGitManager:
    """Manages the destination Git repository lifecycle for one migration run.

    The repo working tree is ``output/`` itself: there is no separate clone and
    nothing is copied around. The local tree is the source of truth; commits are
    created on top of the remote branch from whatever the tree holds.
    """

    def __init__(
        self,
        *,
        repository: str,
        branch: str,
        push: bool,
        on_existing_branch: str,
        repo_root: Path,
        env: Optional[Mapping[str, str]] = None,
        state_path: Optional[Path] = None,
        git_executable: str = "git",
    ) -> None:
        self.repository = str(repository or "").strip()
        self.branch = str(branch or "").strip()
        self.push_enabled = bool(push)
        self.on_existing_branch = str(on_existing_branch or "reuse").strip().lower()
        self.repo_root = Path(repo_root)
        self.state_path = Path(state_path) if state_path else None
        self.git = git_executable
        self._env = self._build_env(env)

    # ── Environment ────────────────────────────────────────────────────────────

    def _build_env(self, env: Optional[Mapping[str, str]]) -> Dict[str, str]:
        merged = dict(os.environ)
        if env:
            merged.update({str(k): str(v) for k, v in env.items()})
        merged.setdefault("GIT_TERMINAL_PROMPT", "0")
        merged.setdefault(
            "GIT_SSH_COMMAND",
            "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15",
        )
        return merged

    # ── Low-level git ───────────────────────────────────────────────────────────

    def _run(
        self,
        args: List[str],
        *,
        cwd: Optional[Path] = None,
        check: bool = True,
        timeout: Optional[float] = 120.0,
    ) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            [self.git, *args],
            cwd=str(cwd) if cwd else None,
            env=self._env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if check and proc.returncode != 0:
            raise OutputGitError(
                f"git {args[0]} failed (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout or '').strip()}"
            )
        return proc

    # ── Validation ────────────────────────────────────────────────────────────

    def validate_access(self, *, timeout: float = 30.0) -> None:
        """Verify the SSH URL is reachable with available credentials.

        Raises OutputGitError with a masked message on failure.
        """
        if not self.repository:
            raise OutputGitError("output.git.repository is empty")
        try:
            proc = self._run(
                ["ls-remote", "--heads", self.repository],
                check=False,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise OutputGitError(f"git executable not found: {self.git}") from exc
        except subprocess.TimeoutExpired as exc:
            raise OutputGitError(
                f"Timed out contacting {mask_repository(self.repository)}"
            ) from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise OutputGitError(
                f"Cannot access {mask_repository(self.repository)}: {detail}"
            )

    def _remote_branch_exists(self) -> bool:
        proc = self._run(
            ["ls-remote", "--heads", self.repository, self.branch],
            check=False,
            timeout=30.0,
        )
        return bool((proc.stdout or "").strip())

    # ── Prepare (attach output/ to the destination repo) ──────────────────────────

    def prepare(self) -> str:
        """Attach the repo root to the destination repo and select the working branch.

        Returns the resolved branch name. Refuses protected branch names.
        Never deletes or rewrites anything under the repo root: the local tree is
        the source of truth and is committed as-is on top of the remote branch.

        When a previous push is still pending and the repo is still attached, the
        local branch (with its pending commit) is preserved — refs are only
        refreshed, the branch pointer is never moved.
        """
        if self.branch in PROTECTED_BRANCHES:
            raise OutputGitError(
                f"Refusing to use protected branch '{self.branch}'. "
                "Set output.git.branch to a dedicated migration branch."
            )

        if (self.repo_root / ".git").exists():
            self._sync_remote_url()
            self._run(["fetch", "origin"], cwd=self.repo_root, check=False, timeout=120.0)
            if self.has_pending_push():
                # Preserve the local commit that failed to push; just refresh refs.
                self._run(["symbolic-ref", "HEAD", f"refs/heads/{self.branch}"],
                          cwd=self.repo_root, check=False)
                return self.branch
            if self.on_existing_branch == "fail" and self._origin_branch_exists():
                raise OutputGitError(
                    f"Branch '{self.branch}' already exists on the remote and "
                    "output.git.on_existing_branch is 'fail'."
                )
            if self._origin_branch_exists():
                self._select_branch()
            else:
                self._run(["checkout", "-B", self.branch], cwd=self.repo_root, check=False)
            self._ensure_gitignore()
            return self.branch

        remote_exists = self._remote_branch_exists()
        if remote_exists and self.on_existing_branch == "fail":
            raise OutputGitError(
                f"Branch '{self.branch}' already exists on the remote and "
                "output.git.on_existing_branch is 'fail'."
            )

        self.repo_root.mkdir(parents=True, exist_ok=True)
        self._run(["init"], cwd=self.repo_root)
        self._run(["remote", "add", "origin", self.repository], cwd=self.repo_root)
        if remote_exists:
            self._run(["fetch", "origin", self.branch], cwd=self.repo_root, timeout=300.0)
            self._select_branch()
        else:
            self._run(["checkout", "-B", self.branch], cwd=self.repo_root)
        self._ensure_gitignore()
        return self.branch

    def _sync_remote_url(self) -> None:
        """Keep the configured repository URL, even when it changed in config."""
        proc = self._run(["remote", "get-url", "origin"], cwd=self.repo_root, check=False)
        current = (proc.stdout or "").strip()
        if current and current != self.repository:
            self._run(["remote", "set-url", "origin", self.repository], cwd=self.repo_root)
        elif not current:
            self._run(["remote", "add", "origin", self.repository], cwd=self.repo_root)

    def archive_remote_branch(self, now: Optional[datetime] = None) -> Optional[str]:
        """Rename the remote working branch to ``<branch>-fail-<YYYYMMDDHHMMSS>``.

        Used by Clean so the next migration starts on a fresh branch instead of
        reusing (and overwriting) the previous one. Returns the archived name, or
        None when there was nothing to archive. Works from a throwaway bare repo,
        so it does not depend on the (possibly already removed) output/.git.
        """
        if self.branch in PROTECTED_BRANCHES:
            raise OutputGitError(f"Refusing to archive protected branch '{self.branch}'.")
        self.validate_access()
        if not self._remote_branch_exists():
            return None
        stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d%H%M%S")
        archived = f"{self.branch}-fail-{stamp}"
        with tempfile.TemporaryDirectory(prefix="sem-archive-") as tmp:
            work = Path(tmp)
            self._run(["init", "--bare", "--quiet", str(work)])
            gd = ["--git-dir", str(work)]
            self._run([*gd, "fetch", self.repository, f"refs/heads/{self.branch}"], timeout=300.0)
            self._run([*gd, "push", self.repository, f"FETCH_HEAD:refs/heads/{archived}"], timeout=300.0)
            self._run([*gd, "push", self.repository, "--delete", f"refs/heads/{self.branch}"], timeout=120.0)
        return archived

    def _origin_branch_exists(self) -> bool:
        proc = self._run(
            ["show-ref", "--verify", f"refs/remotes/origin/{self.branch}"],
            cwd=self.repo_root, check=False,
        )
        return proc.returncode == 0

    def _select_branch(self) -> None:
        """Point HEAD at the branch without touching the working tree."""
        self._run(
            ["update-ref", f"refs/heads/{self.branch}", f"refs/remotes/origin/{self.branch}"],
            cwd=self.repo_root,
        )
        self._run(["symbolic-ref", "HEAD", f"refs/heads/{self.branch}"], cwd=self.repo_root)

    def _ensure_local_excludes(self) -> None:
        """Never publish output/config (LLM credentials), whatever the remote .gitignore says."""
        proc = self._run(["rev-parse", "--git-path", "info/exclude"], cwd=self.repo_root, check=False)
        raw = (proc.stdout or "").strip() if proc.returncode == 0 else ""
        if not raw:
            return
        path = Path(raw) if Path(raw).is_absolute() else self.repo_root / raw
        try:
            current = path.read_text(encoding="utf-8") if path.is_file() else ""
            if "/config/" not in current.splitlines():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(current.rstrip("\n") + ("\n" if current.strip() else "") + "/config/\n", encoding="utf-8")
        except OSError:
            pass

    def _ensure_gitignore(self) -> None:
        """Materialise a .gitignore at the repo root.

        Prefers the .gitignore already committed on the branch (restores it to
        the worktree when missing) so a customised remote version is never
        clobbered; otherwise writes the canonical migration ignore list and
        commits it. This keeps build artefacts (node_modules, dist, target) and
        internal tool state (.migration-state) out of the destination repo.
        """
        self._ensure_local_excludes()
        gi_path = self.repo_root / ".gitignore"
        if gi_path.exists():
            current = gi_path.read_text(encoding="utf-8")
            fixed = _anchor_legacy_config_ignore(current)
            if fixed != current:
                gi_path.write_text(fixed, encoding="utf-8")
            return
        proc = self._run(
            ["cat-file", "-p", f"origin/{self.branch}:.gitignore"],
            cwd=self.repo_root, check=False,
        )
        if proc.returncode == 0 and (proc.stdout or "").strip():
            gi_path.write_text(_anchor_legacy_config_ignore(proc.stdout), encoding="utf-8")
            return
        gi_path.write_text(_MIGRATION_GITIGNORE, encoding="utf-8")
        self._run(["add", ".gitignore"], cwd=self.repo_root)
        self._run(
            ["commit", "-m", "chore: add .gitignore for migration output"],
            cwd=self.repo_root,
        )
        if self.push_enabled:
            try:
                self.push()
            except OutputGitError:
                pass

    # ── Commit + push ────────────────────────────────────────────────────────────

    def has_versioned_content(self) -> bool:
        """True when the repo root holds anything besides git metadata."""
        try:
            return any(
                entry.name not in {".git", ".gitignore"}
                for entry in self.repo_root.iterdir()
            )
        except OSError:
            return False

    def has_changes(self) -> bool:
        proc = self._run(["status", "--porcelain"], cwd=self.repo_root, check=False)
        return bool((proc.stdout or "").strip())

    # ── Commit + push ────────────────────────────────────────────────────────────

    def commit(self, message: str, *, allow_empty: bool = False) -> GitCommitResult:
        """Stage everything under the repo root, commit, and optionally push.

        Skips the commit when:
        - the repo root holds no content besides git metadata (no_content)
        - there is no diff and allow_empty is False (no_changes)
        Records a pending-publication marker if push fails so it can be retried.
        """
        if not allow_empty and not self.has_versioned_content():
            return GitCommitResult(
                committed=False, pushed=False, branch=self.branch,
                skipped_reason="no_content",
            )
        self._run(["add", "-A"], cwd=self.repo_root)
        if not allow_empty and not self.has_changes():
            return GitCommitResult(
                committed=False, pushed=False, branch=self.branch,
                skipped_reason="no_changes",
            )
        commit_args = ["commit", "-m", message]
        if allow_empty:
            commit_args.append("--allow-empty")
        self._run(commit_args, cwd=self.repo_root)
        sha = self._run(["rev-parse", "HEAD"], cwd=self.repo_root).stdout.strip()

        pushed = False
        if self.push_enabled:
            try:
                self.push()
                pushed = True
                self._clear_pending()
            except OutputGitError:
                self._record_pending(message, sha)
                raise
        return GitCommitResult(
            committed=True, pushed=pushed, commit_sha=sha, branch=self.branch,
        )

    def push(self) -> None:
        self._run(
            ["push", "origin", self.branch],
            cwd=self.repo_root,
            timeout=300.0,
        )

    # ── Pending-publication state (retry without re-running AI) ───────────────────

    def _record_pending(self, message: str, commit_sha: str) -> None:
        if not self.state_path:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pending_push": True,
            "message": message,
            "commit_sha": commit_sha,
            "branch": self.branch,
            "repository": mask_repository(self.repository),
            "timestamp": _now_iso(),
        }
        self.state_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _clear_pending(self) -> None:
        if self.state_path and self.state_path.exists():
            try:
                self.state_path.unlink()
            except OSError:
                pass

    def has_pending_push(self) -> bool:
        if not self.state_path or not self.state_path.exists():
            return False
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        return bool(data.get("pending_push"))

    def retry_pending_push(self) -> GitCommitResult:
        """Retry a previously-failed push without re-running any agent.

        If the repo is still attached and holds the pending commit, just push it.
        If the git metadata was lost (e.g. output/ wiped), re-attach to the
        destination and restore the branch content from the remote; when the
        tree still holds content, re-commit it using the stored commit message.
        """
        if not self.has_pending_push():
            return GitCommitResult(committed=False, pushed=False, branch=self.branch,
                                   skipped_reason="nothing_pending")
        data: Dict[str, Any] = {}
        if self.state_path:
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
        message = str(data.get("message") or "").strip()

        repo_has_git = (self.repo_root / ".git").exists()
        if not repo_has_git:
            # Repo metadata is gone: re-attach, then decide from the tree state.
            if not self.has_versioned_content() and not message:
                # Nothing actionable to reconstruct; keep code, clear marker.
                self._clear_pending()
                return GitCommitResult(committed=False, pushed=False, branch=self.branch,
                                       skipped_reason="repo_missing_no_message")
            self.prepare()
            if not self.has_versioned_content():
                # output/ was wiped: restore the branch content from the remote.
                self._run(["reset", "--hard", f"origin/{self.branch}"],
                          cwd=self.repo_root, check=False)
                self._clear_pending()
                return GitCommitResult(committed=False, pushed=False, branch=self.branch,
                                       skipped_reason="restored_from_remote")
            self._run(["add", "-A"], cwd=self.repo_root)
            if not self.has_changes():
                # Remote already has these changes; nothing to push.
                self._clear_pending()
                return GitCommitResult(committed=False, pushed=False, branch=self.branch,
                                       skipped_reason="no_changes")
            self._run(["commit", "-m", message], cwd=self.repo_root)
            sha = self._run(["rev-parse", "HEAD"], cwd=self.repo_root).stdout.strip()
            self.push()
            self._clear_pending()
            return GitCommitResult(committed=True, pushed=True, commit_sha=sha, branch=self.branch)

        self.push()
        self._clear_pending()
        return GitCommitResult(
            committed=False, pushed=True,
            commit_sha=str(data.get("commit_sha") or ""), branch=self.branch,
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── Shared publication lifecycle (headless engine / dashboard) ─────────
#
# The headless engine used by the dashboard and the CLI calls these helpers so both
# surfaces prepare, commit, push, trace and retry exactly the same way.
# No printing: every helper returns values and the caller decides how to log.


@dataclass
class PublishOutcome:
    """Result of a publication step, with a ready-to-log summary line."""
    message: str
    result: Optional[GitCommitResult] = None
    error: str = ""

    def log_line(self) -> str:
        """Return a single human-readable log line (no trailing newline)."""
        label = self.message or "retry"
        if self.error:
            return (f"output git commit/push failed for '{label}': {self.error} "
                    "(generated code is preserved; push can be retried)")
        res = self.result
        if res is None:
            return f"output git: nothing done for '{label}'"
        if res.committed or res.pushed:
            note = "pushed" if res.pushed else "commit only"
            sha = (res.commit_sha or "")[:8] or "-"
            return f"output git: {label} -> {sha} ({note})"
        return f"output git: no changes for '{label}' ({res.skipped_reason}); skipping commit"


def output_git_repo_root(paths: Any) -> Path:
    """Root of the destination repository working tree.

    Args:
        paths: MigrationPaths-like object exposing ``output_root``.

    Returns:
        ``<output_root>`` — the destination branch mirrors the whole output
        tree; there is no separate clone directory.
    """
    return Path(paths.output_root)


def output_git_state_path(paths: Any) -> Path:
    """Pending-push marker path.

    Args:
        paths: MigrationPaths-like object exposing ``state_root``.

    Returns:
        ``<state_root>/output-git-pending.json``.
    """
    return Path(paths.state_root) / "output-git-pending.json"


def build_output_git_manager(
    cfg: Any,
    *,
    application_name: str,
    paths: Any,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[OutputGitManager]:
    """Build the manager from an ``OutputGitConfig`` (None when disabled/unconfigured).

    Args:
        cfg: OutputGitConfig (runtime.config.yaml -> output.git).
        application_name: Name used to derive the branch when ``cfg.branch`` is empty.
        paths: MigrationPaths-like object (output_root, state_root).
        env: Extra environment for git (runtime ``launcher.environment``).

    Returns:
        A configured OutputGitManager, or None.
    """
    if not cfg or not getattr(cfg, "enabled", False) or not getattr(cfg, "repository", ""):
        return None
    return OutputGitManager(
        repository=cfg.repository,
        branch=cfg.branch or derive_branch_name(application_name),
        push=cfg.push,
        on_existing_branch=cfg.on_existing_branch,
        repo_root=output_git_repo_root(paths),
        env=env,
        state_path=output_git_state_path(paths),
    )


def prepare_output_git(manager: OutputGitManager) -> str:
    """Validate SSH access and attach the repo root to the working branch.

    Args:
        manager: Configured manager.

    Returns:
        The resolved branch name.

    Raises:
        OutputGitError: When the repository is unreachable or the branch policy fails.
    """
    manager.validate_access()
    return manager.prepare()


def commit_message(kind: str, label: str) -> str:
    """Commit message for a completed unit.

    Args:
        kind: ``migration`` | ``refactor`` | ``todo``.
        label: Submodule (or module) name.

    Returns:
        ``migration: X`` / ``refactor: X`` / ``todo: resolver pendientes detectados en X``.
    """
    if kind == "refactor":
        return f"refactor: {label}"
    if kind == "todo":
        return f"todo: resolver pendientes detectados en {label}"
    return f"migration: {label}"


def _trace(project_root: Path, run_id: str, manager: OutputGitManager, *, module: str, submodule: str,
           kind: str, sha: str, pushed: bool, error: str = "") -> None:
    try:
        from tracing import trace_output_git_commit
    except ImportError:  # pragma: no cover - tracing is always shipped
        return
    trace_output_git_commit(
        project_root, run_id or "-", module=module, submodule=submodule, kind=kind,
        commit_sha=sha, branch=manager.branch, repository=mask_repository(manager.repository),
        pushed=pushed, error=error,
    )


def publish_unit(
    manager: Optional[OutputGitManager],
    project_root: Path,
    run_id: str,
    *,
    module: str,
    submodule: str,
    kind: str = "migration",
) -> Optional[PublishOutcome]:
    """Commit (and push) a completed unit and trace it. Never raises for Git errors.

    Args:
        manager: Prepared manager, or None when output Git is disabled.
        project_root: Project root (for the events.jsonl trace).
        run_id: Current run id.
        module: Module key.
        submodule: Submodule stem.
        kind: ``migration`` | ``refactor`` | ``todo``.

    Returns:
        PublishOutcome, or None when output Git is disabled.
    """
    if manager is None:
        return None
    message = commit_message(kind, submodule or module)
    try:
        result = manager.commit(message)
    except OutputGitError as exc:
        _trace(project_root, run_id, manager, module=module, submodule=submodule, kind=kind,
               sha="", pushed=False, error=str(exc))
        return PublishOutcome(message=message, error=str(exc))
    if result.committed:
        _trace(project_root, run_id, manager, module=module, submodule=submodule, kind=kind,
               sha=result.commit_sha, pushed=result.pushed)
    return PublishOutcome(message=message, result=result)


def retry_pending(manager: Optional[OutputGitManager], project_root: Path, run_id: str) -> Optional[PublishOutcome]:
    """Retry a push left pending by a previous run (no agent is re-run).

    Args:
        manager: Manager, or None when disabled.
        project_root: Project root (for the trace).
        run_id: Current run id.

    Returns:
        PublishOutcome, or None when disabled / nothing pending.
    """
    if manager is None or not manager.has_pending_push():
        return None
    try:
        result = manager.retry_pending_push()
    except OutputGitError as exc:
        _trace(project_root, run_id, manager, module="", submodule="", kind="retry",
               sha="", pushed=False, error=str(exc))
        return PublishOutcome(message="pending push", error=str(exc))
    if result.pushed:
        _trace(project_root, run_id, manager, module="", submodule="", kind="retry",
               sha=result.commit_sha, pushed=True)
    return PublishOutcome(message="pending push", result=result)


def archive_output_branch(project_root: Path, paths: Any) -> Optional[str]:
    """Rename the configured remote output branch to ``-fail-<timestamp>`` (Clean).

    Returns the archived branch name, or None when output Git is disabled,
    push is off or the branch does not exist on the remote.

    Raises:
        OutputGitError: When the remote cannot be reached or the rename fails.
    """
    from project_setup import application_name
    from runtime_launcher_config import load_launcher_runtime_config

    runtime = load_launcher_runtime_config(project_root)
    if not runtime.output_git.push:
        return None
    manager = build_output_git_manager(
        runtime.output_git, application_name=application_name(project_root),
        paths=paths, env=runtime.environment,
    )
    return manager.archive_remote_branch() if manager else None


def cleanup_output_git(paths: Any) -> bool:
    """Detach the output tree from the destination repo and remove the pending marker.

    Never deletes generated content: only the git metadata (``.git``) under the
    repo root is removed, so 'Clean generated' can wipe the tree while the repo
    linkage and marker go away with it.

    Args:
        paths: MigrationPaths-like object.

    Returns:
        True when git metadata was removed.
    """
    repo_root = output_git_repo_root(paths)
    git_dir = repo_root / ".git"
    removed = git_dir.exists()
    if removed:
        shutil.rmtree(git_dir, onexc=_force_remove)
    try:
        output_git_state_path(paths).unlink(missing_ok=True)
    except OSError:
        pass
    return removed


def _force_remove(func: Any, path: str, _exc: BaseException) -> None:
    """rmtree error hook: git marks object files read-only (fails on Windows)."""
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass
