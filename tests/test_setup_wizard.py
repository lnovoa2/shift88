from __future__ import annotations

import json
from pathlib import Path

import setup_wizard
import yaml


def _configure_paths(monkeypatch, root: Path) -> None:
    monkeypatch.setattr(setup_wizard, "ROOT", root)
    monkeypatch.setattr(setup_wizard, "PROJECT_CONFIG_PATH", root / "project.config.json")
    monkeypatch.setattr(setup_wizard, "ENV_PATH", root / ".env")
    monkeypatch.setattr(setup_wizard, "ENV_EXAMPLE_PATH", root / ".env.example")
    monkeypatch.setattr(setup_wizard, "TARGET_STACKS_ROOT", root / "orchestration" / "target-stacks")


def _write_manifest(root: Path, stack_id: str = "sample_stack", language: str = "targetlang") -> None:
    manifest_dir = root / "orchestration" / "target-stacks" / stack_id
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "stack.manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "stack": {"id": stack_id, "name": "Sample Stack", "status": "ACTIVE"},
                "language": {"id": language},
                "generation": {"output_path": "output/generated/sample"},
                "platforms": ["sample-platform"],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def test_discover_supported_stacks_from_manifests(tmp_path: Path, monkeypatch) -> None:
    _configure_paths(monkeypatch, tmp_path)
    _write_manifest(tmp_path)

    supported = setup_wizard.discover_supported_stacks()

    assert supported == {
        "sample_stack": {
            "manifest": "orchestration/target-stacks/sample_stack/stack.manifest.yaml",
            "language": "targetlang",
            "output_path": "output/generated/sample",
            "platforms": ["sample-platform"],
        }
    }


def test_configure_project_uses_manifest_discovery_without_stack_specific_defaults(tmp_path: Path, monkeypatch) -> None:
    _configure_paths(monkeypatch, tmp_path)
    _write_manifest(tmp_path)

    setup_wizard.configure_project(non_interactive=True)

    data = json.loads((tmp_path / "project.config.json").read_text(encoding="utf-8"))
    assert "active" not in data.get("target_stack", {})
    import config_store

    assert config_store.load_project_config(tmp_path, data)["target_stack"]["active"] == "sample_stack"
    assert "root_package" not in data["backend"]
    assert "main_class" not in data["application"]
    assert "output_path" not in data["backend"]
    assert "output_path" not in data["frontend"]
    assert "router_file" not in data["frontend"]


def test_discover_supported_stacks_preserves_existing_local_entries(tmp_path: Path, monkeypatch) -> None:
    _configure_paths(monkeypatch, tmp_path)
    _write_manifest(tmp_path)

    supported = setup_wizard.discover_supported_stacks({
        "local_stack": {"manifest": "local/stack.manifest.yaml", "language": "locallang"}
    })

    assert supported["local_stack"]["language"] == "locallang"
    assert supported["sample_stack"]["language"] == "targetlang"
