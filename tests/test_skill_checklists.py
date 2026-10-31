from __future__ import annotations

import json
from pathlib import Path

import yaml
from mg import HeadlessMigrator
from target_stack import TargetStackRegistry

from tests.test_mg_cli import write_runtime

COMMON_SKILL = "orchestration/skills/common-rule.yaml"
STACK_SKILL = "orchestration/target-stacks/demo/skills/stack-rule.yaml"
DEFINITION_SKILL = "orchestration/target-stacks/demo/skills/definition.yaml"
PLAIN_SKILL = "orchestration/skills/plain.yaml"


def _write_yaml(root: Path, rel: str, data: dict) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _project(root: Path, monkeypatch) -> HeadlessMigrator:
    runtime = root / "runtime.yaml"
    write_runtime(runtime)
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    (root / "project.config.json").write_text(json.dumps({"target_stack": {"active": "demo"}}), encoding="utf-8")
    _write_yaml(
        root,
        "orchestration/common/common.manifest.yaml",
        {"skills": [COMMON_SKILL, PLAIN_SKILL], "mandatory_skills": {"backend": [COMMON_SKILL], "analyst": [COMMON_SKILL]}},
    )
    _write_yaml(
        root,
        "orchestration/target-stacks/demo/stack.manifest.yaml",
        {
            "stack": {"id": "demo", "name": "Demo"},
            "skills": {"common": "inherit", "specific": [DEFINITION_SKILL, STACK_SKILL]},
            "mandatory_skills": {"backend": [DEFINITION_SKILL]},
        },
    )
    _write_yaml(
        root,
        COMMON_SKILL,
        {
            "title": "Common Rule",
            "body": "Long prose that agents never open.",
            "checklist": {
                "when": "Always.",
                "backend": ["Write output under {{ spec_output_dir }}.", "Never skip the gate."],
                "analyst": ["Record the gate verdict."],
            },
        },
    )
    _write_yaml(
        root,
        STACK_SKILL,
        {"title": "Stack Rule", "checklist": {"when": "When the submodule exposes an API.", "backend": ["Use the stack adapter."]}},
    )
    _write_yaml(
        root,
        DEFINITION_SKILL,
        {
            "title": "Definition",
            "target_stack_definition": {"agent_directives": {"backend": "Prose directive."}},
            "checklist": {"when": "Always.", "backend": ["Definition item."]},
        },
    )
    _write_yaml(root, PLAIN_SKILL, {"title": "Plain", "body": "No checklist here."})
    agents = root / "orchestration" / "agents"
    recipes = root / "orchestration" / "recipes"
    agents.mkdir(parents=True)
    recipes.mkdir(parents=True)
    for agent in ("analyst", "backend", "validator", "fix"):
        (agents / f"{agent}.md").write_text(f"# {agent} role", encoding="utf-8")
        (recipes / f"{agent}.yaml").write_text("prompt: |\n  Recipe body for {{ module }}.\n", encoding="utf-8")
    return HeadlessMigrator(root)


def _write_pack(migrator: HeadlessMigrator, applicable: dict) -> None:
    spec_dir = migrator._task_spec_dir("ModuleA", "SubA")
    spec_dir.mkdir(parents=True, exist_ok=True)
    block = yaml.safe_dump({"applicable_skills": applicable}, sort_keys=False)
    (spec_dir / "submodule-task-pack.md").write_text(f"# Pack\n\n```yaml\n{block}```\n\n## Next\n", encoding="utf-8")


def test_backend_prompt_inlines_mandatory_and_assigned_checklists(tmp_path: Path, monkeypatch) -> None:
    migrator = _project(tmp_path, monkeypatch)
    _write_pack(migrator, {"backend": {"required": [PLAIN_SKILL], "conditional": [{"skill": STACK_SKILL, "activate_when": "API present"}]}})

    prompt = migrator._recipe_prompt("backend", "ModuleA", "SubA")

    assert "## SKILL CHECKLISTS (apply every item; verify each one before finishing)" in prompt
    assert f"### Common Rule — `{COMMON_SKILL}`\nApplies when: Always (mandatory for your role).\n- [ ] Write output under" in prompt
    assert "- [ ] Never skip the gate." in prompt
    assert f"### Stack Rule — `{STACK_SKILL}`\nApplies when: API present\n- [ ] Use the stack adapter." in prompt
    assert "### Skills without inline checklist (open each file)" in prompt
    assert f"- `{PLAIN_SKILL}`" in prompt
    assert "{{ spec_output_dir }}" not in prompt
    assert prompt.index("## SKILL CHECKLISTS") < prompt.index("## AGENT ROLE") < prompt.index("Recipe body for ModuleA.")
    assert f"— `{DEFINITION_SKILL}`" not in prompt
    assert "Long prose that agents never open." not in prompt


def test_validator_and_fix_fall_back_to_implement_agent_assignments(tmp_path: Path, monkeypatch) -> None:
    migrator = _project(tmp_path, monkeypatch)
    _write_pack(migrator, {"backend": {"conditional": [{"skill": STACK_SKILL, "activate_when": "API present"}]}})

    assert migrator._assigned_skills("validator", "ModuleA", "SubA") == [(STACK_SKILL, "API present")]
    assert migrator._assigned_skills("fix", "ModuleA", "SubA") == [(STACK_SKILL, "API present")]
    assert migrator._assigned_skills("backend", "ModuleA", "SubA") == [(STACK_SKILL, "API present")]

    _write_pack(migrator, {"backend": [STACK_SKILL], "validator": {"required": [PLAIN_SKILL]}})
    assert migrator._assigned_skills("validator", "ModuleA", "SubA") == [(PLAIN_SKILL, "")]


def test_analyst_receives_mandatory_and_catalog_checklists(tmp_path: Path, monkeypatch) -> None:
    migrator = _project(tmp_path, monkeypatch)

    block = migrator._skill_checklists_block("analyst", "ModuleA", "SubA")

    assert "- Mandatory skills always apply." in block
    assert f"### Common Rule — `{COMMON_SKILL}`\nApplies when: Always (mandatory for your role).\n- [ ] Record the gate verdict." in block
    assert PLAIN_SKILL not in block
    assert STACK_SKILL not in block


def test_no_skills_yields_no_block(tmp_path: Path, monkeypatch) -> None:
    migrator = _project(tmp_path, monkeypatch)

    assert migrator._skill_checklists_block("fix", "ModuleA", "SubA") == ""


def test_stack_definition_checklist_replaces_prose_directives(tmp_path: Path, monkeypatch) -> None:
    _project(tmp_path, monkeypatch)
    stack = TargetStackRegistry(tmp_path, {"target_stack": {"active": "demo"}}).resolve("demo")

    assert stack.mandatory_skills("backend") == [COMMON_SKILL, DEFINITION_SKILL]
    assert stack.definition_checklist("backend") == ["Definition item."]
    assert stack.agent_directives("backend") == "## Target Stack Directives (apply every item)\n\n- [ ] Definition item."
    assert stack.skill_checklist(DEFINITION_SKILL, "backend")["inlined"] is True
    assert stack.skill_checklist(PLAIN_SKILL, "backend") == {"title": "Plain", "when": "", "items": [], "inlined": False}


def test_checklist_items_already_in_prompt_are_not_repeated() -> None:
    checklists = "\n".join(
        [
            "---",
            "## SKILL CHECKLISTS (apply every item; verify each one before finishing)",
            "",
            "- If two items conflict: the task pack prevails.",
            "### A — `a.yaml`",
            "Applies when: x",
            "- [ ] Keep me.",
            "- [ ] Never run offline.",
            "",
            "### B — `b.yaml`",
            "Applies when: y",
            "- [ ] keep me",
            "",
            "### Skills without inline checklist (open each file)",
            "- `c.yaml`",
        ]
    )
    rendered = "## Recipe\n- Never run offline\n"

    out = HeadlessMigrator._dedup_checklists(HeadlessMigrator, checklists, rendered)

    assert "- [ ] Keep me." in out
    assert "Never run offline" not in out  # already rendered by the recipe
    assert "### B" not in out  # every item of B already listed above
    assert "### Skills without inline checklist (open each file)\n- `c.yaml`" in out
    assert "If two items conflict" in out
