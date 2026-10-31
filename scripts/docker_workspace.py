"""Host/container path contract shared by Docker CLI operations."""
from __future__ import annotations

import os
import posixpath
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from string import Template
from typing import Mapping

import yaml


@dataclass(frozen=True)
class DockerWorkspace:
    root: Path
    config: Path
    mounts: Mapping[str, Path]
    environment: Mapping[str, str]

    @classmethod
    def from_host(cls, root: Path, config: Path) -> "DockerWorkspace":
        mounts: dict[str, Path] = {}
        destinations: dict[str, str] = {}
        hosts: dict[str, Path] = {}
        for name, default_host, default_target in (
            ("INPUT", root / "input", "/app/input"),
            ("OUTPUT", root / "output", "/app/output"),
            ("PRE_MIGRATION", root / "pre-migration", "/app/pre-migration"),
            ("LEGACY_CODE", None, "/app/input/code"),
            ("GENERATED_CODE", None, "/app/output/generated"),
            ("LEGACY_GRAPH", None, "/app/pre-migration/codegraph/legacy"),
            ("TARGET_GRAPH", None, "/app/pre-migration/codegraph/target"),
        ):
            defaults = {
                "LEGACY_CODE": hosts.get("INPUT", root / "input") / "code",
                "GENERATED_CODE": hosts.get("OUTPUT", root / "output") / "generated",
                "LEGACY_GRAPH": hosts.get("PRE_MIGRATION", root / "pre-migration") / "codegraph/legacy",
                "TARGET_GRAPH": hosts.get("PRE_MIGRATION", root / "pre-migration") / "codegraph/target",
            }
            host = Path(os.environ.get(f"MG_{name}_HOST") or default_host or defaults[name]).expanduser().resolve()
            target = (
                os.environ.get(f"MG_{name}_CONTAINER_PATH") or default_target
                if name in {"LEGACY_CODE", "GENERATED_CODE", "LEGACY_GRAPH", "TARGET_GRAPH"}
                else default_target
            )
            if not PurePosixPath(target).is_absolute() or ".." in PurePosixPath(target).parts:
                raise ValueError(f"MG_{name}_CONTAINER_PATH must be an absolute container path")
            target = posixpath.normpath(target)
            if target in mounts or target in {"/app", "/config/runtime.yaml", "/app/project.config.json"}:
                raise ValueError(f"conflicting Docker mount destination: {target}")
            hosts[name], destinations[name], mounts[target] = host, target, host
        mounts["/config/runtime.yaml"] = config
        mounts["/app/project.config.json"] = root / "project.config.json"
        environment = {
            "SEM_IN_CONTAINER": "1",
            "SEM_PROJECT_ROOT": "/app",
            "SEM_WORKSPACE_ROOT": "/app",
            "SEM_RUNTIME_ROOT": "/app",
            "SEM_RUNTIME_CONFIG": "/config/runtime.yaml",
            **{f"SEM_{name}_ROOT": destinations[name] for name in (
                "LEGACY_CODE", "GENERATED_CODE", "LEGACY_GRAPH", "TARGET_GRAPH"
            )},
            "SEM_LEGACY_LIBS_ROOT": os.environ.get("MG_LEGACY_LIBS_CONTAINER_PATH", ""),
            "SEM_MIGRATED_LIBS_ROOT": os.environ.get("MG_MIGRATED_LIBS_CONTAINER_PATH", ""),
            "SEM_CODEGRAPH_ROOT": destinations["PRE_MIGRATION"] + "/codegraph",
        }
        return cls(root, config, mounts, environment)

    def host_path(self, container_path: str) -> Path:
        target = PurePosixPath(posixpath.normpath(container_path))
        for destination, source in sorted(self.mounts.items(), key=lambda item: len(item[0]), reverse=True):
            try:
                return source / target.relative_to(destination)
            except ValueError:
                continue
        raise ValueError(f"configured container path is not persistently mounted: {container_path}")

    def runtime_paths(self) -> dict[str, str]:
        raw = (yaml.safe_load(self.config.read_text(encoding="utf-8")) or {}) if self.config.is_file() else {}
        if not isinstance(raw, dict):
            raise ValueError("runtime config must be a mapping")
        paths = raw.get("paths") or {}
        if not isinstance(paths, dict):
            raise ValueError("runtime paths must be a mapping")
        environment = {**os.environ, **self.environment}
        result = {}
        for name, default in (
            ("output_root", "/app/output"),
            ("generated_code_root", self.environment["SEM_GENERATED_CODE_ROOT"]),
            ("state_root", self.environment["SEM_GENERATED_CODE_ROOT"] + "/.migration-state"),
        ):
            value = self.environment["SEM_GENERATED_CODE_ROOT"] if name == "generated_code_root" else str(paths.get(name) or default)
            expanded = Template(value).safe_substitute(environment)
            if "$" in expanded:
                raise ValueError(f"cannot resolve runtime path {name}: {expanded}")
            result[name] = posixpath.normpath(posixpath.join("/app", expanded))
        return result

    def state_root(self) -> Path:
        return self.host_path(self.runtime_paths()["state_root"])

    def validate_clean_paths(self) -> None:
        paths = self.runtime_paths()
        for name, value in paths.items():
            host = self.host_path(value)
            allowed = [self.mounts["/app/output"]]
            if name != "output_root":
                allowed.append(self.mounts[self.environment["SEM_GENERATED_CODE_ROOT"]])
            if not any(host == root or root in host.parents for root in allowed):
                raise ValueError(f"refusing clean: configured {name} does not belong to this workspace's output mounts")
