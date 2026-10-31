from __future__ import annotations

import json
from pathlib import Path

import yaml
from target_stack import (
    _TEMPLATE_KEYS,
    TargetStack,
    TargetStackRegistry,
    resolve_template_values,
)

ROOT = Path(__file__).resolve().parents[1]


def _project_config() -> dict:
    return json.loads((ROOT / "project.config.json").read_text(encoding="utf-8"))


def test_active_id_prefers_active_then_default() -> None:
    cfg = {"target_stack": {"default": "java_react", "active": "dotnet"}}
    assert TargetStackRegistry(ROOT, cfg).active_id() == "dotnet"

    cfg_no_active = {"target_stack": {"default": "java_react"}}
    assert TargetStackRegistry(ROOT, cfg_no_active).active_id() == "java_react"


def test_supported_ids_includes_registered_stacks() -> None:
    registry = TargetStackRegistry(ROOT, _project_config())
    supported = registry.supported_ids()
    assert "java_react" in supported


def test_project_config_persists_only_active_stack_selection() -> None:
    target_stack = _project_config().get("target_stack")
    assert set(target_stack) <= {"active", "active_app", "deployment"}


def test_resolve_java_react_is_java_and_has_directives() -> None:
    values = resolve_template_values(ROOT, _project_config(), "java_react")
    # Every template key must be present so no {{ token }} is left dangling.
    assert set(_TEMPLATE_KEYS).issubset(values.keys())
    assert values["target_stack"] == "java_react"
    assert values["target_stack_language"] == "java"
    # Java stack must keep its concrete agent directives (backward compatibility).
    assert values["target_stack_backend_directives"].strip()
    assert values["target_stack_validator_directives"].strip()
    assert values["target_stack_skills_catalog"].strip()


def test_resolve_dotnet_angular_is_csharp_and_has_directives() -> None:
    import pytest
    manifest = ROOT / "orchestration" / "target-stacks" / "dotnet_angular" / "stack.manifest.yaml"
    if not manifest.exists():
        pytest.skip("dotnet_angular stack manifest not yet implemented")
    values = resolve_template_values(ROOT, _project_config(), "dotnet_angular")
    assert set(_TEMPLATE_KEYS).issubset(values.keys())
    assert values["target_stack"] == "dotnet_angular"
    assert values["target_stack_language"] == "csharp"
    assert values["target_stack_backend_directives"].strip()
    assert values["target_stack_validator_directives"].strip()
    assert values["target_stack_skills_catalog"].strip()


def test_all_template_keys_are_strings() -> None:
    values = resolve_template_values(ROOT, _project_config(), "java_react")
    assert all(isinstance(v, str) for v in values.values())


def test_unknown_stack_never_raises_and_returns_empty_tokens() -> None:
    values = resolve_template_values(ROOT, _project_config(), "does_not_exist")
    assert set(_TEMPLATE_KEYS).issubset(values.keys())
    assert values["target_stack"] == "does_not_exist"
    # No manifest -> no directives, but resolution must not crash.
    assert values["target_stack_backend_directives"] == ""


def test_display_labels_return_commercial_names() -> None:
    """display_labels() returns manifest stack.name, not the raw technical id."""
    registry = TargetStackRegistry(ROOT, _project_config())
    labels = dict(registry.display_labels())  # {id: display_name}

    assert labels["java_react"] == "React + Java"

    # id must be stable — the saved config key never changes
    assert "java_react" in labels

    # display name is distinct from its id
    assert labels["java_react"] != "java_react"


def test_display_labels_fallback_to_id_when_no_manifest_name(tmp_path) -> None:
    """When no manifest can be found, legacy synthetic descriptors fall back to the id."""
    cfg = {
        "target_stack": {
            "active": "java_react",
            "supported_stacks": {
                "java_react": {"manifest": "nonexistent.yaml"},
                "sample_stack": {"manifest": "also_nonexistent.yaml"},
            },
        }
    }
    labels = dict(TargetStackRegistry(tmp_path, cfg).display_labels())
    assert labels["java_react"] == "java_react"
    assert labels["sample_stack"] == "sample_stack"


def _make_stack(manifest_skills: dict, common_skills: list) -> TargetStack:
    common = {"skills": common_skills}
    manifest = {"stack": {"id": "test", "name": "Test"}, "skills": manifest_skills}
    return TargetStack("test", {}, manifest, common, ROOT)


def test_common_inherit_flag_merges_common_skills() -> None:
    """``common: inherit`` (explicit) merges common skills before stack-specific ones."""
    stack = _make_stack(
        {"common": "inherit", "specific": ["stack-skill.yaml"]},
        ["common-skill.yaml"],
    )
    skills = stack.skills()
    assert skills == ["common-skill.yaml", "stack-skill.yaml"]


def test_common_absent_defaults_to_inherit() -> None:
    """Omitting ``common`` is treated as ``inherit`` — safe default for new stacks."""
    stack = _make_stack(
        {"specific": ["stack-skill.yaml"]},
        ["common-skill.yaml"],
    )
    skills = stack.skills()
    assert skills == ["common-skill.yaml", "stack-skill.yaml"]


def test_common_none_opts_out_of_common_skills() -> None:
    """``common: none`` skips common skills entirely — explicit opt-out."""
    stack = _make_stack(
        {"common": "none", "specific": ["stack-skill.yaml"]},
        ["common-skill.yaml"],
    )
    skills = stack.skills()
    assert skills == ["stack-skill.yaml"]
    assert "common-skill.yaml" not in skills


def test_real_stacks_inherit_common_skills() -> None:
    """Production stacks declare ``common: inherit`` and the common catalog is merged."""
    registry = TargetStackRegistry(ROOT, _project_config())
    stack = registry.resolve("java_react")
    skills = stack.skills()
    assert any("orchestration/skills/" in s for s in skills), (
        "java_react should inherit common skills"
    )
    assert any("target-stacks/java-spring/" in s for s in skills), (
        "java_react should have stack-specific skills"
    )


def test_discovered_manifest_path_requires_only_active_selection(tmp_path) -> None:
    """A stack is available when its target-stack manifest exists on disk.

    The project config persists only target_stack.active; stack metadata is
    resolved by following the selected stack into target-stack files.
    """
    stack_id = "dotnet"
    manifest_dir = tmp_path / "orchestration" / "target-stacks" / stack_id
    manifest_dir.mkdir(parents=True)
    manifest = {
        "stack": {"id": stack_id, "name": ".NET / C#"},
        "language": {"id": "csharp"},
        "skills": {"common": "inherit", "specific": []},
        "generation": {"output_path": "output/generated/dotnet"},
        "agent_directives": {
            k: f"# {k} directives for dotnet"
            for k in ("analyst", "backend", "frontend", "validator", "fix")
        },
    }
    (manifest_dir / "stack.manifest.yaml").write_text(yaml.dump(manifest), encoding="utf-8")

    # Provide a minimal common manifest so the registry can load it from tmp_path.
    common_dir = tmp_path / "orchestration" / "common"
    common_dir.mkdir(parents=True)
    (common_dir / "common.manifest.yaml").write_text(yaml.dump({"skills": []}), encoding="utf-8")

    cfg = {"target_stack": {"active": stack_id}}
    values = resolve_template_values(tmp_path, cfg, stack_id)
    assert set(_TEMPLATE_KEYS).issubset(values.keys())
    assert values["target_stack"] == stack_id
    assert values["target_stack_language"] == "csharp"
    # Directives loaded from discovered target-stack files, not from project config.
    assert values["target_stack_backend_directives"].strip()


def test_java_react_resolves_architecture_configuration_and_precedence() -> None:
    values = resolve_template_values(ROOT, _project_config(), "java_react")
    assert values["target_architecture_mode"] == "analyst_decides"
    assert values["target_architecture_selected"] == "UNSELECTED"
    assert values["target_architecture_decision"] == "assessment"


def test_schema_data_libraries_build_before_their_consumers() -> None:
    stack = TargetStackRegistry(ROOT, _project_config()).resolve("java_react")
    validators = stack.validators()
    assert validators[0]["id"] == "data-libraries-build"
    assert validators[0]["command"] == "mvn -B install"
    assert validators[0]["working_dir"] == "output/generated/data-libraries"
    assert validators[0]["applies_when"] == "file_exists:output/generated/data-libraries/pom.xml"
    assert "orchestration/target-stacks/java-spring/skills/schema-data-library-policy.yaml" in stack.skills()


def test_deployment_platform_directives_apply_at_stack_level() -> None:
    cfg = _project_config()
    base = resolve_template_values(ROOT, cfg, "java_react")
    assert base["target_stack_deployment"] == ""
    assert "Deployment Platform: Cloud" not in base["target_stack_backend_directives"]

    cfg["target_stack"]["deployment"] = "cloud"
    aws = resolve_template_values(ROOT, cfg, "java_react")
    assert aws["target_stack_deployment"] == "cloud"
    for agent in ("analyst", "backend", "frontend", "validator", "fix"):
        assert "Deployment Platform: Cloud" in aws[f"target_stack_{agent}_directives"]
    assert base["target_stack_backend_directives"] in aws["target_stack_backend_directives"]
