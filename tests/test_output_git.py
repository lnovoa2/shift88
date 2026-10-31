"""Tests for output Git publication (scripts/output_git.py) and config loading.

Covers the acceptance criteria:
  1.  SSH URL configurable as destination repository (config parsing).
  3.  Branch feature/sem_<app> auto-derived and normalised.
  4.  All submodules work on the same branch.
  5.  Each completed submodule with changes produces its own commit.
  6.  Commit name identifies the submodule.
  7.  Push after each commit.
  10. A failed push can be retried without repeating the migration.
  11. Commit SHA is retained for the submodule.
  12. Never write to main / master / develop.

The repo working tree is ``output/`` itself (no separate clone): the manager
attaches the directory to a local bare "remote" so no SSH access is required.
The git protocol is identical from OutputGitManager's point of view.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Optional

import pytest
from output_git import (
    OutputGitError,
    OutputGitManager,
    derive_branch_name,
    mask_repository,
    normalize_branch_component,
)

# ─────────────────────────────────────────────────────────────────────────────
# Branch derivation / normalisation
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("test-project", "test-project"),
        ("Test Project", "test-project"),
        ("mi_aplicacion", "mi-aplicacion"),
        ("App!!  Name", "app-name"),
        ("", "app"),
        ("---", "app"),
        ("café/app", "caf-app"),
    ],
)
def test_normalize_branch_component(raw: str, expected: str) -> None:
    assert normalize_branch_component(raw) == expected


def test_derive_branch_name() -> None:
    assert derive_branch_name("test-project") == "feature/sem_test-project"
    assert derive_branch_name("Mi Aplicacion") == "feature/sem_mi-aplicacion"


def test_mask_repository_hides_credentials() -> None:
    assert mask_repository("https://user:token@host/x.git") == "https://***@host/x.git"
    # SSH scp-style URLs have no credentials to mask.
    assert mask_repository("git@gitlab.com:client/app.git") == "git@gitlab.com:client/app.git"


# ─────────────────────────────────────────────────────────────────────────────
# Config loading (runtime.config.yaml -> output.git)
# ─────────────────────────────────────────────────────────────────────────────

def _write_runtime(tmp_path: Path, body: str) -> Path:
    (tmp_path / "orchestration").mkdir(parents=True, exist_ok=True)
    path = tmp_path / "orchestration" / "runtime.config.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_output_git_config_defaults_when_absent(tmp_path: Path) -> None:
    from runtime_launcher_config import load_launcher_runtime_config

    _write_runtime(tmp_path, "product: sem\nlauncher:\n  default_model: sonnet\n")
    cfg = load_launcher_runtime_config(tmp_path).output_git
    assert cfg.enabled is False
    assert cfg.repository == ""
    assert cfg.push is True
    assert cfg.on_existing_branch == "reuse"


def test_output_git_config_parsed(tmp_path: Path) -> None:
    from runtime_launcher_config import load_launcher_runtime_config

    _write_runtime(
        tmp_path,
        "product: sem\n"
        "output:\n"
        "  git:\n"
        "    enabled: true\n"
        "    repository: git@gitlab.com:client/app.git\n"
        "    branch: feature/sem_test-project\n"
        "    push: false\n"
        "    on_existing_branch: fail\n",
    )
    cfg = load_launcher_runtime_config(tmp_path).output_git
    assert cfg.enabled is True
    assert cfg.repository == "git@gitlab.com:client/app.git"
    assert cfg.branch == "feature/sem_test-project"
    assert cfg.push is False
    assert cfg.on_existing_branch == "fail"


def test_output_git_config_invalid_on_existing_falls_back(tmp_path: Path) -> None:
    from runtime_launcher_config import load_launcher_runtime_config

    _write_runtime(
        tmp_path,
        "product: sem\noutput:\n  git:\n    enabled: true\n    on_existing_branch: nonsense\n",
    )
    cfg = load_launcher_runtime_config(tmp_path).output_git
    assert cfg.on_existing_branch == "reuse"


# ─────────────────────────────────────────────────────────────────────────────
# OutputGitManager against a local bare "remote"
# ─────────────────────────────────────────────────────────────────────────────

def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


requires_git = pytest.mark.skipif(not _git_available(), reason="git not available")


def _init_bare_remote(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], capture_output=True, check=True)
    return remote


def _make_manager(tmp_path: Path, remote: Path, *, push: bool = True,
                  branch: str = "feature/sem_test-project",
                  on_existing: str = "reuse",
                  repo_root: Optional[Path] = None) -> OutputGitManager:
    root = repo_root if repo_root is not None else tmp_path / "output"
    root.mkdir(parents=True, exist_ok=True)
    return OutputGitManager(
        repository=str(remote),
        branch=branch,
        push=push,
        on_existing_branch=on_existing,
        repo_root=root,
        env={
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e",
        },
        state_path=tmp_path / "state" / "pending.json",
    )


def _write(mgr: OutputGitManager, rel: str, content: str) -> None:
    target = mgr.repo_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _remote_log(remote: Path, branch: str) -> str:
    out = subprocess.run(
        ["git", "--git-dir", str(remote), "log", "--format=%s", branch],
        cwd=str(remote), capture_output=True, check=True,
    ).stdout
    return out.decode("utf-8", errors="replace")


def _tracked(mgr: OutputGitManager) -> list:
    out = subprocess.run(["git", "ls-files"], cwd=str(mgr.repo_root), capture_output=True).stdout
    return [p for p in out.decode("utf-8", errors="replace").strip().splitlines() if p]


def _force_rw(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


@requires_git
def test_validate_access_ok_and_prepare(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.validate_access()
    branch = mgr.prepare()
    assert branch == "feature/sem_test-project"
    assert (mgr.repo_root / ".git").exists()


@requires_git
def test_validate_access_bad_repo_raises(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path, tmp_path / "does-not-exist.git")
    with pytest.raises(OutputGitError):
        mgr.validate_access()


@requires_git
@pytest.mark.parametrize("branch", ["main", "master", "develop"])
def test_prepare_refuses_protected_branch(tmp_path: Path, branch: str) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote, branch=branch)
    with pytest.raises(OutputGitError):
        mgr.prepare()


@requires_git
def test_prepare_attaches_without_touching_existing_files(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    _write(mgr, "generated/backend/App.java", "class App {}")
    before = (mgr.repo_root / "generated" / "backend" / "App.java").read_text(encoding="utf-8")

    mgr.prepare()

    after = (mgr.repo_root / "generated" / "backend" / "App.java").read_text(encoding="utf-8")
    assert after == before, "prepare() must never rewrite existing output files"


@requires_git
def test_commit_per_submodule_and_push(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()

    _write(mgr, "generated/backend/App.java", "class App {}")
    r1 = mgr.commit("migration: Configuración y Arranque")
    assert r1.committed and r1.pushed and r1.commit_sha

    _write(mgr, "generated/backend/Model.java", "class Model {}")
    r2 = mgr.commit("migration: Modelo de Datos")
    assert r2.committed and r2.pushed
    assert r2.commit_sha != r1.commit_sha

    # Remote has both commits on the migration branch (criterion 4, 5, 6, 7).
    log = _remote_log(remote, "feature/sem_test-project")
    assert "migration: Configuración y Arranque" in log
    assert "migration: Modelo de Datos" in log


@requires_git
def test_commit_skipped_when_no_changes(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    _write(mgr, "generated/frontend/src/App.tsx", "export default function App() {}")
    mgr.commit("migration: First")
    result = mgr.commit("migration: Empty")
    assert result.committed is False
    assert result.skipped_reason == "no_changes"


@requires_git
def test_commit_skipped_when_output_empty(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()

    result = mgr.commit("migration: Nothing")
    assert result.committed is False
    assert result.skipped_reason == "no_content"


@requires_git
def test_failed_push_records_pending_and_can_retry(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    _write(mgr, "generated/backend/App.java", "class App {}")

    # Break the remote so push fails, commit still succeeds locally.
    subprocess.run(
        ["git", "remote", "set-url", "origin", str(tmp_path / "gone.git")],
        cwd=str(mgr.repo_root), capture_output=True, check=True,
    )
    with pytest.raises(OutputGitError):
        mgr.commit("migration: Configuración y Arranque")
    assert mgr.has_pending_push()
    state = json.loads((tmp_path / "state" / "pending.json").read_text(encoding="utf-8"))
    assert state["pending_push"] is True
    assert state["commit_sha"]

    # Restore remote and retry the push without re-running the migration.
    subprocess.run(
        ["git", "remote", "set-url", "origin", str(remote)],
        cwd=str(mgr.repo_root), capture_output=True, check=True,
    )
    retry = mgr.retry_pending_push()
    assert retry.pushed is True
    assert mgr.has_pending_push() is False
    log = _remote_log(remote, "feature/sem_test-project")
    assert "migration: Configuración y Arranque" in log


@requires_git
def test_reuse_existing_remote_branch(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    _write(mgr, "generated/backend/App.java", "class App {}")
    mgr.commit("migration: First")

    # A second manager (fresh output tree) must reuse the existing branch.
    mgr2 = _make_manager(tmp_path, remote, repo_root=tmp_path / "second" / "output")
    mgr2.prepare()
    _write(mgr2, "generated/backend/App.java", "class App {}\n// more")
    r = mgr2.commit("migration: Second")
    assert r.committed and r.pushed
    log = _remote_log(remote, "feature/sem_test-project")
    assert "migration: First" in log and "migration: Second" in log


@requires_git
def test_fail_policy_when_branch_exists(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    _write(mgr, "generated/backend/App.java", "class App {}")
    mgr.commit("migration: First")

    mgr2 = _make_manager(tmp_path, remote, on_existing="fail")
    with pytest.raises(OutputGitError):
        mgr2.prepare()


@requires_git
def test_prepare_preserves_repo_with_pending_push(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    _write(mgr, "generated/backend/App.java", "class App {}")

    # Push fails but the local commit is created; a pending marker is written.
    subprocess.run(
        ["git", "remote", "set-url", "origin", str(tmp_path / "gone.git")],
        cwd=str(mgr.repo_root), capture_output=True, check=True,
    )
    with pytest.raises(OutputGitError):
        mgr.commit("migration: Configuración y Arranque")
    assert mgr.has_pending_push()
    local_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(mgr.repo_root),
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    # A fresh manager (same repo root) preparing again must keep the pending commit.
    subprocess.run(
        ["git", "remote", "set-url", "origin", str(remote)],
        cwd=str(mgr.repo_root), capture_output=True, check=True,
    )
    mgr2 = _make_manager(tmp_path, remote)
    mgr2.prepare()
    preserved_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(mgr2.repo_root),
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert preserved_head == local_head

    retry = mgr2.retry_pending_push()
    assert retry.pushed is True
    assert mgr2.has_pending_push() is False
    assert "migration: Configuración y Arranque" in _remote_log(
        remote, "feature/sem_test-project"
    )


@requires_git
def test_retry_recommits_when_git_metadata_lost(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    _write(mgr, "generated/backend/App.java", "class App {}")

    subprocess.run(
        ["git", "remote", "set-url", "origin", str(tmp_path / "gone.git")],
        cwd=str(mgr.repo_root), capture_output=True, check=True,
    )
    with pytest.raises(OutputGitError):
        mgr.commit("migration: Modelo de Datos")
    assert mgr.has_pending_push()

    # Simulate lost git metadata while the output tree stays intact.
    shutil.rmtree(mgr.repo_root / ".git", onerror=_force_rw)
    assert not (mgr.repo_root / ".git").exists()

    # Retry must re-attach and re-commit the tree (no AI rerun), then push.
    retry = mgr.retry_pending_push()
    assert retry.committed is True and retry.pushed is True and retry.commit_sha
    assert mgr.has_pending_push() is False
    assert "migration: Modelo de Datos" in _remote_log(
        remote, "feature/sem_test-project"
    )


@requires_git
def test_retry_restores_from_remote_when_output_wiped(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    _write(mgr, "generated/backend/App.java", "class App {}")
    assert mgr.commit("migration: First").pushed

    subprocess.run(
        ["git", "remote", "set-url", "origin", str(tmp_path / "gone.git")],
        cwd=str(mgr.repo_root), capture_output=True, check=True,
    )
    _write(mgr, "generated/backend/Model.java", "class Model {}")
    with pytest.raises(OutputGitError):
        mgr.commit("migration: Modelo de Datos")
    assert mgr.has_pending_push()

    # Simulate a full wipe of output/ (content and git metadata).
    shutil.rmtree(mgr.repo_root, onerror=_force_rw)
    assert not mgr.repo_root.exists()

    # Retry re-attaches and restores the branch content from the remote; the
    # unpushed pending commit is gone (single-site tradeoff), the marker clears.
    retry = mgr.retry_pending_push()
    assert retry.pushed is False and retry.skipped_reason == "restored_from_remote"
    assert mgr.has_pending_push() is False
    assert (mgr.repo_root / "generated" / "backend" / "App.java").exists()
    assert "migration: First" in _remote_log(remote, "feature/sem_test-project")


@requires_git
def test_prepare_writes_and_commits_gitignore(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()

    gi = mgr.repo_root / ".gitignore"
    assert gi.exists(), ".gitignore must be created by prepare()"
    content = gi.read_text(encoding="utf-8")
    for entry in ("node_modules/", "dist/", ".migration-state/"):
        assert entry in content, f"{entry} missing from .gitignore"

    log = _remote_log(remote, "feature/sem_test-project")
    assert "chore: add .gitignore" in log, ".gitignore commit must be pushed"


@requires_git
def test_prepare_restores_gitignore_committed_on_branch(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    _write(mgr, "generated/backend/App.java", "class App {}")
    mgr.commit("migration: First")

    # Second output tree attaches to the existing branch: the committed
    # .gitignore is restored to the worktree (never clobbered nor deleted).
    mgr2 = _make_manager(tmp_path, remote, repo_root=tmp_path / "second" / "output")
    mgr2.prepare()
    assert (mgr2.repo_root / ".gitignore").exists()
    assert "node_modules/" in (mgr2.repo_root / ".gitignore").read_text(encoding="utf-8")


@requires_git
def test_source_config_packages_published_but_root_config_not(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()

    java = "generated/reimplemented-libs/lib/src/main/java/es/acme/config/AppConfig.java"
    _write(mgr, java, "class AppConfig {}")
    _write(mgr, "config/llm.json", "{\"key\": \"secret\"}")

    assert mgr.commit("migration: Config").committed
    tracked = set(_tracked(mgr))
    assert java in tracked
    assert "config/llm.json" not in tracked


@requires_git
def test_prepare_anchors_legacy_config_ignore_rule(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    gi = mgr.repo_root / ".gitignore"
    gi.write_text("node_modules/\nconfig/\n*.class\n", encoding="utf-8")

    mgr.prepare()

    assert gi.read_text(encoding="utf-8") == "node_modules/\n/config/\n*.class\n"


@requires_git
def test_node_modules_excluded_from_commit(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()

    _write(mgr, "generated/frontend/src/index.ts", "export {};")
    nm = mgr.repo_root / "generated" / "frontend" / "node_modules" / "react" / "index.js"
    nm.parent.mkdir(parents=True, exist_ok=True)
    nm.write_text("module.exports={}", encoding="utf-8")

    result = mgr.commit("migration: Frontend")
    assert result.committed and result.pushed

    tracked = subprocess.run(
        ["git", "ls-files", "generated/frontend/node_modules"],
        cwd=str(mgr.repo_root), capture_output=True,
    ).stdout.decode("utf-8", errors="replace").strip()
    assert tracked == "", "node_modules must not be tracked in the commit"


@requires_git
def test_everything_in_output_is_published(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()

    _write(mgr, "generated/frontend/src/App.tsx", "export default function App() {}")
    _write(mgr, "generated/backend/src/Main.java", "class Main {}")
    _write(mgr, "generated/integration-clients/consulta-moneda-soap/pom.xml", "<project/>")
    _write(mgr, "generated/reimplemented-libs/utils/pom.xml", "<project/>")
    _write(mgr, "generated/specs/submodule-task-pack.md", "# spec")
    _write(mgr, "generated/reports/backend-noop-report.md", "# report")
    _write(mgr, "logs/launcher.log", "[launcher] run\n")
    (mgr.repo_root / "generated" / ".migration-state").mkdir(parents=True, exist_ok=True)
    (mgr.repo_root / "generated" / ".migration-state" / "analyst.done").write_text("1")

    result = mgr.commit("migration: App")
    assert result.committed and result.pushed

    tracked = set(_tracked(mgr))
    assert {"generated/frontend/src/App.tsx", "generated/backend/src/Main.java",
            "generated/integration-clients/consulta-moneda-soap/pom.xml",
            "generated/reimplemented-libs/utils/pom.xml",
            "generated/specs/submodule-task-pack.md",
            "generated/reports/backend-noop-report.md",
            "logs/launcher.log"} <= tracked
    assert not any(p.startswith("generated/.migration-state") for p in tracked), \
        ".migration-state must never be published"


@requires_git
def test_specs_only_output_still_publishes(tmp_path: Path) -> None:
    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()

    _write(mgr, "generated/specs/submodule-task-pack.md", "# spec only")

    result = mgr.commit("migration: SpecsOnly")
    assert result.committed and result.pushed
    assert "generated/specs/submodule-task-pack.md" in _tracked(mgr)


@requires_git
def test_archive_remote_branch_renames_to_fail_with_timestamp(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    remote = _init_bare_remote(tmp_path)
    mgr = _make_manager(tmp_path, remote)
    mgr.prepare()
    _write(mgr, "generated/backend/App.java", "class App {}")
    assert mgr.commit("migration: A").pushed

    archived = mgr.archive_remote_branch(datetime(2026, 10, 20, 17, 32, 0, tzinfo=timezone.utc))

    assert archived == "feature/sem_test-project-fail-20261020173200"
    heads = subprocess.run(
        ["git", "--git-dir", str(remote), "branch", "--format=%(refname:short)"],
        capture_output=True, check=True, text=True,
    ).stdout.split()
    assert heads == [archived]
    assert "migration: A" in _remote_log(remote, archived)


@requires_git
def test_archive_remote_branch_noop_when_branch_missing(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path, _init_bare_remote(tmp_path))
    assert mgr.archive_remote_branch() is None


@requires_git
def test_archive_remote_branch_refuses_protected(tmp_path: Path) -> None:
    mgr = _make_manager(tmp_path, _init_bare_remote(tmp_path), branch="main")
    with pytest.raises(OutputGitError):
        mgr.archive_remote_branch()
