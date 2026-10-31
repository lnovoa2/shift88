#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from env_config import merge_env_values, parse_env_file
from target_stack import TargetStackRegistry

try:
    import yaml
except ImportError:  # pragma: no cover - setup can still run with existing config
    yaml = None  # type: ignore

ROOT = Path(__file__).resolve().parents[1]
PROJECT_CONFIG_PATH = ROOT / "project.config.json"
ENV_PATH = ROOT / ".env"
ENV_EXAMPLE_PATH = ROOT / ".env.example"
TARGET_STACKS_ROOT = ROOT / "orchestration" / "target-stacks"


def prompt(label: str, default: str = "", required: bool = False) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        value = input(f"{label}{suffix}: ").strip()
        if not value:
            value = default
        if value or not required:
            return value
        print("Required value.")


def slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return cleaned or "migration-project"


def load_project_config() -> dict[str, Any]:
    from config_store import load_project_config as _load

    data = _load(ROOT)
    return data if isinstance(data, dict) else {}


def write_project_config(data: dict[str, Any]) -> None:
    from config_store import save_project_config, strip_ui_keys

    save_project_config(ROOT, data)  # DB is the source of truth for UI-managed keys
    PROJECT_CONFIG_PATH.write_text(json.dumps(strip_ui_keys(data), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _read_stack_manifest(path: Path) -> dict[str, Any]:
    if yaml is None:
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, Exception):
        return {}
    return data if isinstance(data, dict) else {}


def _stack_descriptor_from_manifest(path: Path) -> tuple[str, dict[str, Any]] | None:
    manifest = _read_stack_manifest(path)
    stack = manifest.get("stack") if isinstance(manifest.get("stack"), dict) else {}
    stack_id = str(stack.get("id") or path.parent.name).strip()
    if not stack_id:
        return None

    registry = TargetStackRegistry(ROOT, {"target_stack": {"active": stack_id}})
    resolved = registry.resolve(stack_id)
    descriptor: dict[str, Any] = {"manifest": str(path.relative_to(ROOT))}
    if resolved.language:
        descriptor["language"] = resolved.language
    if resolved.output_path:
        descriptor["output_path"] = resolved.output_path
    if resolved.platforms:
        descriptor["platforms"] = resolved.platforms
    return stack_id, descriptor


def discover_supported_stacks(existing: Any = None) -> dict[str, Any]:
    supported = dict(existing) if isinstance(existing, dict) else {}
    for manifest_path in sorted(TARGET_STACKS_ROOT.glob("*/stack.manifest.yaml")):
        descriptor = _stack_descriptor_from_manifest(manifest_path)
        if descriptor is None:
            continue
        stack_id, values = descriptor
        supported.setdefault(stack_id, values)
    return supported


def _selected_stack(target_stack: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    supported = discover_supported_stacks()
    stack_id = str(target_stack.get("active") or target_stack.get("default") or "").strip()
    if not stack_id and supported:
        stack_id = next(iter(supported))
    descriptor = supported.get(stack_id)
    return stack_id, descriptor if isinstance(descriptor, dict) else {}


def _is_java_stack(descriptor: dict[str, Any]) -> bool:
    language = str(descriptor.get("language") or "").strip().lower()
    if language == "java":
        return True
    backend = descriptor.get("backend")
    return isinstance(backend, dict) and str(backend.get("language") or "").strip().lower() == "java"


def configure_env(non_interactive: bool = False, provider: str = "") -> None:
    existing = parse_env_file(ENV_PATH)
    provider = "copilot"
    updates = {"AI_PROVIDER": provider, "COPILOT_GITHUB_TOKEN": existing.get("COPILOT_GITHUB_TOKEN", "")}
    if not non_interactive:
        print("\nAI runtime")
        updates["COPILOT_GITHUB_TOKEN"] = prompt(
            "GitHub token for Copilot (leave empty to connect it from the dashboard)",
            existing.get("COPILOT_GITHUB_TOKEN", ""), required=False)
    merge_env_values(ENV_PATH, updates, preserve_existing=True)
    print(f"Wrote {ENV_PATH.relative_to(ROOT)}")


def configure_project(non_interactive: bool = False) -> None:
    data = load_project_config()
    project = data.setdefault("project", {})
    target_stack = data.setdefault("target_stack", {})
    app = data.setdefault("application", {})
    backend = data.setdefault("backend", {})
    frontend = data.setdefault("frontend", {})
    legacy = data.setdefault("legacy", {})
    database = data.setdefault("database", {})
    docs = data.setdefault("documentation", {})
    migration = data.setdefault("migration", {})

    supported = discover_supported_stacks()
    if not target_stack.get("active") and supported:
        target_stack["active"] = next(iter(supported))
    _, stack_descriptor = _selected_stack(target_stack)
    java_stack = _is_java_stack(stack_descriptor)

    if non_interactive:
        name = str(project.get("name") or "generic-migration-project")
        package = str(backend.get("root_package") or "com.example.migration") if java_stack else ""
        frontend_name = str(frontend.get("app_name") or "migrated-frontend")
    else:
        print("\nTarget project")
        name = prompt("Project name", str(project.get("name") or "generic-migration-project"), required=True)
        package = ""
        if java_stack:
            package = prompt("Java root package", str(backend.get("root_package") or "com.example.migration"), required=True)
        frontend_name = prompt("Frontend app name", str(frontend.get("app_name") or slugify(name)), required=True)

    slug = slugify(name)
    project.update({"name": name, "slug": slug})
    if java_stack:
        group_id = ".".join(package.split(".")[:-1]) or package
        project.update({"package_base": group_id, "package_suffix": package.split(".")[-1]})
        app.update({"main_class": f"{package}.MigratedApplication"})
        backend.update({"group_id": group_id, "artifact_id": f"{slug}-backend", "root_package": package})
    for key in ("output_path", "owned_paths", "spring_boot_version", "java_version"):
        backend.pop(key, None)
    app.update({"display_name": name})
    frontend.update({"app_name": frontend_name})
    for key in ("output_path", "router_file"):
        frontend.pop(key, None)
    active_stack = _selected_stack(target_stack)[0] or next(iter(supported), "")
    target_stack.clear()
    target_stack["active"] = active_stack
    legacy.setdefault("contains_legacy_sql", True)
    legacy.update({"root_path": "input/code", "default_read_only": True})
    database.update({"ddl_path": "input/db", "engine": "auto", "default_read_only": True})
    docs.update({"root_path": "input/documentation", "default_read_only": True})
    migration.update({"project_name": name})
    migration.setdefault("capacidad_order", [])
    migration.setdefault("um_order", [])
    write_project_config(data)
    print(f"Wrote {PROJECT_CONFIG_PATH.relative_to(ROOT)}")


def ensure_env_exists() -> None:
    if ENV_PATH.exists() or not ENV_EXAMPLE_PATH.exists():
        return
    ENV_PATH.write_text(ENV_EXAMPLE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    print("Created .env from .env.example")


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure Plataforma de desarrollo orquestado local project and AI credentials.")
    parser.add_argument("--non-interactive", action="store_true", help="Write missing defaults without prompting.")
    parser.add_argument("--provider", choices=["copilot"], default="copilot", help="AI provider to configure.")
    parser.add_argument("--env-only", action="store_true", help="Only update .env.")
    parser.add_argument("--project-only", action="store_true", help="Only update project.config.json.")
    args = parser.parse_args()
    ensure_env_exists()
    if not args.project_only:
        configure_env(non_interactive=args.non_interactive, provider=args.provider)
    if not args.env_only:
        configure_project(non_interactive=args.non_interactive)
    print("Run `sem-check --skip-tests` (or `python scripts/check_project.py --skip-tests`) next.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
