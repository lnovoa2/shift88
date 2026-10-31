import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_container_defaults_do_not_include_a_developer_project() -> None:
    project = json.loads((ROOT / "deployment/project.default.json").read_text())
    assert project["project"]["name"] == ""
    assert project["project"]["slug"] == ""
    assert project["source"]["git"] == {"repository": "", "branch": ""}
    assert project["target_stack"]["active_app"] == ""
    runtime = yaml.safe_load((ROOT / "deployment/runtime.cloud.example.yaml").read_text())
    assert not runtime.get("output", {}).get("git", {}).get("enabled", False)


def test_container_context_excludes_private_config_and_nested_build_dependencies() -> None:
    rules = set((ROOT / ".dockerignore").read_text().splitlines())
    assert {
        ".env", ".env.*", "input", "output", "state", "pre-migration/codegraph",
        "orchestration/runtime.config.yaml", "project.config.json",
        "**/node_modules", "**/__pycache__", "dashboard/dist",
    } <= rules


def test_runtime_cli_dependencies_have_a_reproducible_lockfile() -> None:
    manifest = json.loads((ROOT / "deployment/cli/package.json").read_text())
    lock = json.loads((ROOT / "deployment/cli/package-lock.json").read_text())
    assert lock["packages"][""]["dependencies"] == manifest["dependencies"]
    for name, version in manifest["dependencies"].items():
        assert lock["packages"][f"node_modules/{name}"]["version"] == version
    assert not manifest.get("pnpm", {}).get("supportedArchitectures")
