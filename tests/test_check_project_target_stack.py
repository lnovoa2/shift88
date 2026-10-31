from __future__ import annotations

from pathlib import Path

import yaml
from check_project import Checker


def _write_stack(root: Path, stack_id: str, manifest: dict, *, contract_leak: bool = False) -> dict:
    manifest_dir = root / "orchestration" / "target-stacks" / stack_id
    manifest_dir.mkdir(parents=True)
    skills_dir = manifest_dir / "skills"
    skills_dir.mkdir()
    (skills_dir / "sample-policy.yaml").write_text("id: sample-policy\n", encoding="utf-8")
    (manifest_dir / "stack.manifest.yaml").write_text(yaml.dump(manifest), encoding="utf-8")

    agents_dir = root / "orchestration" / "agents"
    recipes_dir = root / "orchestration" / "recipes"
    agents_dir.mkdir(parents=True)
    recipes_dir.mkdir(parents=True)
    if contract_leak:
        (agents_dir / "backend.md").write_text("forbidden-framework-marker", encoding="utf-8")
        (recipes_dir / "backend.yaml").write_text("prompt: forbidden-build-command", encoding="utf-8")
    else:
        (agents_dir / "backend.md").write_text("produce executable target-language code", encoding="utf-8")
        (recipes_dir / "backend.yaml").write_text("prompt: use selected stack validators", encoding="utf-8")

    return {
        "target_stack": {
            "active": stack_id,
            "supported_stacks": {
                stack_id: {"language": "targetlang"},
            },
        }
    }


def _manifest(*, status: str = "ACTIVE", todo: bool = False, validators: bool = True, guards: bool = False) -> dict:
    directive = "TODO define stack policy" if todo else "Use stack-owned files only."
    manifest = {
        "stack": {"id": "sample_stack", "name": "Sample Stack", "status": status},
        "language": {"id": "targetlang"},
        "generation": {"output_path": "output/generated/sample"},
        "skills": {
            "common": "none",
            "specific": ["orchestration/target-stacks/sample_stack/skills/sample-policy.yaml"],
        },
        "validators": ([{"id": "test", "command": "run-stack-tests", "gate": "required"}] if validators else []),
        "agent_directives": {
            agent: directive
            for agent in ("analyst", "backend", "frontend", "validator", "fix")
        },
    }
    if guards:
        manifest["contract_guards"] = {
            "forbidden_terms": ["forbidden-framework-marker", "forbidden-build-command"],
        }
    return manifest


def _failures(checker: Checker) -> list[str]:
    return [result.name for result in checker.results if result.status == "FAIL"]


def test_common_prompt_encapsulation_rejects_declared_stack_terms(tmp_path: Path) -> None:
    data = _write_stack(tmp_path, "sample_stack", _manifest())
    (tmp_path / "orchestration" / "agents" / "frontend.md").write_text(
        "This common prompt mentions sample_stack directly.",
        encoding="utf-8",
    )
    checker = Checker(tmp_path, skip_tests=True)

    checker.check_common_prompt_stack_encapsulation(data)

    assert "common prompt stack encapsulation: orchestration/agents/frontend.md" in _failures(checker)


def test_active_target_stack_rejects_missing_skill(tmp_path: Path) -> None:
    manifest = _manifest()
    manifest["skills"] = {"common": "none", "specific": ["orchestration/target-stacks/sample_stack/skills/missing.yaml"]}
    data = _write_stack(tmp_path, "sample_stack", manifest)
    checker = Checker(tmp_path, skip_tests=True)

    checker.check_project_target_stack(data)

    assert "target stack skill: orchestration/target-stacks/sample_stack/skills/missing.yaml" in _failures(checker)


def test_active_target_stack_rejects_manifest_outside_project_root(tmp_path: Path) -> None:
    data = {
        "target_stack": {
            "active": "sample_stack",
            "supported_stacks": {
                "sample_stack": {"manifest": "../outside.yaml"},
            },
        }
    }
    checker = Checker(tmp_path, skip_tests=True)

    checker.check_project_target_stack(data)

    assert "target stack manifest path" in _failures(checker)


def test_active_target_stack_rejects_template_manifest(tmp_path: Path) -> None:
    data = _write_stack(tmp_path, "sample_stack", _manifest(status="TEMPLATE"))
    checker = Checker(tmp_path, skip_tests=True)

    checker.check_project_target_stack(data)

    assert "target stack status" in _failures(checker)


def test_active_target_stack_rejects_validator_without_command(tmp_path: Path) -> None:
    manifest = _manifest()
    manifest["validators"] = [{"id": "empty"}]
    data = _write_stack(tmp_path, "sample_stack", manifest)
    checker = Checker(tmp_path, skip_tests=True)

    checker.check_project_target_stack(data)

    assert "target stack validator #1" in _failures(checker)


def test_active_target_stack_rejects_todo_directives(tmp_path: Path) -> None:
    data = _write_stack(tmp_path, "sample_stack", _manifest(todo=True))
    checker = Checker(tmp_path, skip_tests=True)

    checker.check_project_target_stack(data)

    assert "target stack directive: backend" in _failures(checker)
    assert "target stack directive: validator" in _failures(checker)


def test_stack_rejects_declared_backend_contract_leakage(tmp_path: Path) -> None:
    data = _write_stack(tmp_path, "sample_stack", _manifest(guards=True), contract_leak=True)
    checker = Checker(tmp_path, skip_tests=True)

    checker.check_project_target_stack(data)

    assert "target stack contract guard: orchestration/agents/backend.md" in _failures(checker)
    assert "target stack contract guard: orchestration/recipes/backend.yaml" in _failures(checker)


def test_active_target_stack_accepts_complete_non_java_contract(tmp_path: Path) -> None:
    data = _write_stack(tmp_path, "sample_stack", _manifest())
    checker = Checker(tmp_path, skip_tests=True)

    checker.check_project_target_stack(data)

    assert _failures(checker) == []
