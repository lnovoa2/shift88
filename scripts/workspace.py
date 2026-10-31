"""
Centralised workspace path resolution for shift88.

MigrationPaths is the single source of truth for all filesystem paths used
during a migration. Consumers receive resolved, absolute Path objects and never
build paths from string literals themselves.

Two logical partitions:

  Workspace (persistent)          Runtime (ephemeral / reconstructible)
  ─────────────────────           ──────────────────────────────────────
  input/                          tmp / cache
  output/generated/
  output/generated/.migration-state/
  output/logs/ (runs/<run_id>/, modules/)
  pre-migration/

In local development both partitions default to the project root.
In Kubernetes a PVC can be mounted at workspace_root while pod-local disk
is used as runtime_root; shift88 only sees the resolved paths.

Priority for workspace_root resolution:
  1. SEM_WORKSPACE_ROOT environment variable
  2. storage.workspace_root (or paths.workspace_root) in runtime.yaml
  3. project_root (default — backward-compatible)

Priority for runtime_root resolution:
  1. SEM_RUNTIME_ROOT environment variable
  2. storage.runtime_root (or paths.runtime_root) in runtime.yaml
  3. workspace_root (default — same partition)

Individual paths.* keys override derived defaults exactly as before.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Mapping


class WorkspaceMode(Enum):
    """Informational — does not change filesystem access logic."""
    LOCAL = "local"       # workspace_root == project_root
    EXTERNAL = "external" # workspace_root is separate (Docker volume / PVC)


@dataclass
class WorkspaceStatus:
    ok: bool
    mode: WorkspaceMode
    workspace_root: Path
    runtime_root: Path
    errors: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        if self.ok:
            return f"Workspace READY [{self.mode.value}] root={self.workspace_root}"
        return "Workspace UNAVAILABLE: " + "; ".join(self.errors)


class MigrationPaths:
    """Resolved filesystem paths for one shift88 project.

    Construct once per project root (or per runtime.yaml load) and pass the
    instance around instead of building paths from string literals.
    """

    def __init__(
        self,
        project_root: Path,
        raw: Mapping[str, Any] | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        raw = raw or {}
        paths_cfg = raw.get("paths") if isinstance(raw.get("paths"), dict) else {}
        storage_cfg = raw.get("storage") if isinstance(raw.get("storage"), dict) else {}

        # workspace_root — base for all persistent migration data
        self.workspace_root = self._pick_root(
            os.environ.get("SEM_WORKSPACE_ROOT"),
            storage_cfg.get("workspace_root") or paths_cfg.get("workspace_root"),
            self.project_root,
        )

        # runtime_root — base for ephemeral / reconstructible data
        self.runtime_root = self._pick_root(
            os.environ.get("SEM_RUNTIME_ROOT"),
            storage_cfg.get("runtime_root") or paths_cfg.get("runtime_root"),
            self.workspace_root,
        )

        # ── Input (read-only source material) ────────────────────────────────
        self.input_root = self._path(paths_cfg.get("input_root"), self.workspace_root / "input")
        self.legacy_code = self._path(
            os.environ.get("SEM_LEGACY_CODE_ROOT") or paths_cfg.get("legacy_code"),
            self.input_root / "code",
        )
        self.legacy_libraries = self._path(
            os.environ.get("SEM_LEGACY_LIBS_ROOT") or paths_cfg.get("legacy_libraries"),
            self.legacy_code / "libs",
        )
        self.migrated_libraries = self._path(
            os.environ.get("SEM_MIGRATED_LIBS_ROOT") or paths_cfg.get("migrated_libraries"),
            self.input_root / "libs",
        )
        self.ddl = self._path(paths_cfg.get("ddl"), self.input_root / "db")
        self.documentation = self._path(paths_cfg.get("documentation"), self.input_root / "documentation")

        # ── Output (persistent generated artifacts) ───────────────────────────
        self.output_root = self._path(paths_cfg.get("output_root"), self.workspace_root / "output")
        self._generated_logical_root = self._path(
            paths_cfg.get("generated_code_root"), self.output_root / "generated",
        )
        self.generated_root = self._path(
            os.environ.get("SEM_GENERATED_CODE_ROOT") or paths_cfg.get("generated_code_root"),
            self.output_root / "generated",
        )
        self.state_root = self._path(
            paths_cfg.get("state_root"),
            self.generated_root / ".migration-state",
        )
        # All logs live under output/logs/ (runs/, modules/ and cross-run files).
        # A legacy `paths.logs_root` (e.g. /app/logs) is ignored on purpose so
        # launcher.log, events.jsonl and live.log can never be split again.
        self.logs_root: Path = self.output_root / "logs"

        # ── Pre-migration artifacts (persistent) ──────────────────────────────
        self.pre_migration_root: Path = self.workspace_root / "pre-migration"

        # CodeGraph stores exactly two isolated projects beneath this root.
        self.codegraph_root = self._path(
            os.environ.get("SEM_CODEGRAPH_ROOT") or paths_cfg.get("codegraph_root"),
            self.pre_migration_root / "codegraph",
        )
        self.legacy_graph_root = self._path(
            os.environ.get("SEM_LEGACY_GRAPH_ROOT") or paths_cfg.get("legacy_graph_root"),
            self.codegraph_root / "legacy",
        )
        self.target_graph_root = self._path(
            os.environ.get("SEM_TARGET_GRAPH_ROOT") or paths_cfg.get("target_graph_root"),
            self.codegraph_root / "target",
        )

    def graph_project(self, graph: str) -> Path:
        """The two isolated CodeGraph projects; no repository-root index is used."""
        if graph not in {"legacy", "target"}:
            raise ValueError(f"Unknown CodeGraph project: {graph}")
        return self.legacy_graph_root if graph == "legacy" else self.target_graph_root

    @property
    def legacy_path_prefix(self) -> str:
        """Canonical source path."""
        try:
            relative = self.legacy_code.relative_to(self.workspace_root)
        except ValueError:
            try:
                parent = self.input_root.relative_to(self.workspace_root)
            except ValueError:
                parent = Path("input")
            relative = parent / self.legacy_code.name
        return relative.as_posix().rstrip("/") + "/"

    @property
    def generated_path_prefix(self) -> str:
        """Canonical generated-code path, even when its storage is external."""
        try:
            relative = self._generated_logical_root.relative_to(self.workspace_root)
        except ValueError:
            try:
                parent = self.output_root.relative_to(self.workspace_root)
            except ValueError:
                parent = Path("output")
            relative = parent / "generated"
        return relative.as_posix().rstrip("/") + "/"

    # ── Named accessors ───────────────────────────────────────────────────────

    def specs_dir(self, module: str, submodule: str) -> Path:
        """Task-pack and report artefacts for a (module, submodule) pair."""
        return self.generated_root / "specs" / module / submodule

    def reports_dir(self, module: str, submodule: str) -> Path:
        """Defect/fix reports for a (module, submodule) pair."""
        return self.generated_root / "reports" / module / submodule

    def run_log_dir(self, run_id: str) -> Path:
        """All logs of a single run: live.log, launcher.log, events.jsonl, summary.md."""
        return self.logs_root / "runs" / run_id

    @property
    def module_logs_root(self) -> Path:
        """Per module/submodule logs accumulated across runs."""
        return self.logs_root / "modules"

    def run_status_dir(self, run_id: str) -> Path:
        """Terminal-summary JSON directory for a single migration run."""
        return self.output_root / "run-status" / run_id

    @property
    def migration_context_path(self) -> Path:
        return self.pre_migration_root / "migration-context.json"

    @property
    def selection_path(self) -> Path:
        return self.pre_migration_root / "selected-input-mode.json"

    def mode(self) -> WorkspaceMode:
        if self.workspace_root == self.project_root:
            return WorkspaceMode.LOCAL
        return WorkspaceMode.EXTERNAL

    # ── Path safety ───────────────────────────────────────────────────────────

    @staticmethod
    def safe_component(value: str) -> str:
        """Sanitise a path component (module/submodule name) so it cannot escape
        the workspace via path traversal.  Mirrors _safe_path() in mg.py."""
        cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", str(value or "")).strip()
        return cleaned.replace("/", "_").replace("\\", "_") or "unnamed"

    def safe_child(self, *parts: str) -> Path:
        """Resolve workspace_root / *parts ensuring the result stays inside
        workspace_root.  Raises ValueError on path-traversal attempts."""
        target = self.workspace_root
        for part in parts:
            target = (target / part).resolve()
        try:
            target.relative_to(self.workspace_root)
        except ValueError:
            raise ValueError(
                f"Path traversal detected: {parts!r} escapes workspace {self.workspace_root}"
            )
        return target

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _pick_root(
        self,
        env_value: str | None,
        cfg_value: str | None,
        fallback: Path,
    ) -> Path:
        for raw in (env_value, cfg_value):
            text = str(raw or "").strip()
            if text:
                resolved = Path(os.path.expandvars(os.path.expanduser(text)))
                return resolved.resolve() if resolved.is_absolute() else (self.project_root / resolved).resolve()
        return fallback

    def _path(self, value: Any, fallback: Path) -> Path:
        text = str(value or "").strip()
        if not text:
            return fallback
        expanded = Path(os.path.expandvars(os.path.expanduser(text)))
        return expanded if expanded.is_absolute() else (self.project_root / expanded).resolve()


# Backward-compatibility alias so existing `from mg import CloudPaths` keeps working
# if anyone ever imports it directly.
CloudPaths = MigrationPaths


# ─────────────────────────────────────────────────────────────────────────────
# WorkspaceValidator
# ─────────────────────────────────────────────────────────────────────────────

class WorkspaceValidator:
    """Validates that the workspace is accessible and writable before a migration
    starts.  Only checks operations that shift88 actually performs."""

    def __init__(self, paths: MigrationPaths) -> None:
        self._paths = paths

    def validate(self) -> WorkspaceStatus:
        errors: list[str] = []
        root = self._paths.workspace_root
        mode = self._paths.mode()

        # 1. Root must exist or be creatable
        if not root.exists():
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                errors.append(f"Cannot create workspace root {root}: {exc}")
                return WorkspaceStatus(ok=False, mode=mode, workspace_root=root, runtime_root=self._paths.runtime_root, errors=errors)

        # 2. Must be a directory
        if not root.is_dir():
            errors.append(f"Workspace root is not a directory: {root}")
            return WorkspaceStatus(ok=False, mode=mode, workspace_root=root, runtime_root=self._paths.runtime_root, errors=errors)

        # 3. Write access — create a temp file, write, rename, delete
        try:
            fd, tmp_path_str = tempfile.mkstemp(prefix=".sem_check_", dir=root)
            tmp_path = Path(tmp_path_str)
            try:
                os.close(fd)
                tmp_path.write_text("ok", encoding="utf-8")
                renamed = tmp_path.with_name(tmp_path.name + ".renamed")
                tmp_path.rename(renamed)
                renamed.unlink()
            except OSError as exc:
                errors.append(f"Workspace not writable ({root}): {exc}")
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError as exc:
            errors.append(f"Cannot create files in workspace ({root}): {exc}")

        # 4. Subdirectory creation
        try:
            test_dir = root / ".sem_check_dir"
            test_dir.mkdir(exist_ok=True)
            test_dir.rmdir()
        except OSError as exc:
            errors.append(f"Cannot create directories in workspace ({root}): {exc}")

        # 5. Runtime root (only if different from workspace)
        if self._paths.runtime_root != self._paths.workspace_root:
            rt = self._paths.runtime_root
            if not rt.exists():
                try:
                    rt.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    errors.append(f"Cannot create runtime root {rt}: {exc}")
            elif not rt.is_dir():
                errors.append(f"Runtime root is not a directory: {rt}")

        # 6. Disk space (best-effort — not available on all filesystems)
        try:
            usage = shutil.disk_usage(root)
            free_mb = usage.free // (1024 * 1024)
            if free_mb < 50:
                errors.append(f"Low disk space in workspace: {free_mb} MB free")
        except OSError:
            pass  # filesystem may not support statvfs

        ok = len(errors) == 0
        return WorkspaceStatus(
            ok=ok,
            mode=mode,
            workspace_root=root,
            runtime_root=self._paths.runtime_root,
            errors=errors,
        )
