"""Stack Builder: sufficiency, staged generation, validation and safe registration."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import stack_builder as sb  # noqa: E402
from agent_step import AgentSelection, StepResult  # noqa: E402
from target_stack import TargetStackRegistry  # noqa: E402

SPEC = {
    "name": "Python FastAPI",
    "language": "python",
    "workload": "backend",
    "frameworks": "Python 3.12, FastAPI 0.115, SQLAlchemy 2",
    "architecture": "Hexagonal: domain, application, adapters under src/app",
    "build_tooling": "uv 0.8 with pyproject.toml and uv.lock; create src/app and install with uv sync --frozen",
    "test_strategy": "pytest 8 with local fixtures and targeted business-rule tests",
    "validators": [{"id": "pytest", "command": "pytest -q", "working_dir": "output/generated/backend", "kind": "test"}],
}


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    shutil.copytree(REPO_ROOT / "orchestration", tmp_path / "orchestration")
    (tmp_path / "project.config.json").write_text(json.dumps({"target_stack": {"active": "java_react"}}), encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def _selection(monkeypatch: pytest.MonkeyPatch) -> None:
    sel = AgentSelection("copilot", "copilot", "m", "m", {"command": ["x"]}, [])
    monkeypatch.setattr(sb, "resolve_selection", lambda root, **kw: sel)


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _generate(workspace: Path, stack_id: str = "python_fastapi", extra_skill: dict | None = None) -> None:
    d = f"orchestration/target-stacks/{stack_id.replace('_', '-')}"
    base = workspace / d
    sdef = f"{stack_id.replace('_', '-')}-stack-definition"
    directives = {a: f"Follow FastAPI hexagonal conventions as {a}." for a in sb.STACK_AGENTS}
    _write(base / f"skills/{sdef}.yaml", {
        "version": 1, "id": sdef, "title": "Python FastAPI Stack Definition", "status": "ACTIVE",
        "purpose": "Concrete Python FastAPI facts.",
        "target_stack_definition": {
            "stack": {"id": stack_id, "version": 1, "name": "Python FastAPI", "status": "ACTIVE", "description": "API"},
            "language": {"id": "python"}, "workload": SPEC["workload"],
            "toolchain": {"versions": SPEC["frameworks"], "bootstrap": SPEC["build_tooling"], "testing": SPEC["test_strategy"]},
            "architecture": {"summary": "Hexagonal under src/app"},
            "validators": [{"id": "pytest", "kind": "test", "command": "pytest -q",
                            "working_dir": "output/generated/backend", "gate": "required"}],
            "generation": {"output_path": "output/generated"}, "agent_directives": directives},
        "checklist": {"when": "always", **{a: ["Respect the hexagonal layers"] for a in sb.STACK_AGENTS}},
    })
    _write(base / "skills/fastapi-routing-policy.yaml", {
        "version": 1, "id": "fastapi-routing-policy", "title": "FastAPI Routing Policy", "status": "ACTIVE",
        "purpose": "Routers per bounded context with dependency injection.",
        "checklist": {"when": "HTTP endpoints are in scope.", "backend": ["Use APIRouter"]}})
    skills = [f"{d}/skills/{sdef}.yaml", f"{d}/skills/fastapi-routing-policy.yaml"]
    if extra_skill:
        _write(base / f"skills/{extra_skill['id']}.yaml", extra_skill)
        skills.append(f"{d}/skills/{extra_skill['id']}.yaml")
    _write(base / "stack.manifest.yaml", {
        "version": 1.0, "stack": {"id": stack_id, "status": "ACTIVE"},
        "skills": {"common": "inherit", "specific": skills[:1]},
        "mandatory_skills": {"backend": [skills[1]]}})
    _write(base / "capabilities.yaml", {"capabilities": {"http_api": {
        "default_active": True, "description": "REST API", "skills": skills[1:]}}})


def _runner(sufficient: bool = True, **kw):
    def run(prompt: str, cwd: Path, selection):
        assessment = {"protocol_version": 1, "sufficient": sufficient, "missing": [], "inferred": [],
                      "core_overlap": [], "compatibility": {
                          "status": "compatible" if sufficient else "needs_review",
                          "evidence": ["Python 3.12 supports the supplied FastAPI baseline; backend owns src/app."],
                          "risks": [] if sufficient else ["ORM choice unresolved."]}}
        if sufficient:
            _generate(cwd, **kw)
        else:
            assessment["missing"] = [{"field": "frameworks", "why": "No ORM given", "question": "Which ORM?"}]
        (cwd / "assessment.json").write_text(json.dumps(assessment))
        return StepResult(True)
    return run


def _ids(root: Path) -> list[str]:
    return TargetStackRegistry(root).supported_ids()


def test_existing_stack_is_valid_for_the_validator() -> None:
    assert sb.validate_stack(REPO_ROOT, "java_react")["valid"]


def test_java_stack_skills_pass_the_same_edit_gate_as_the_dashboard(
    project: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import skill_semantic_review
    from stack_skill_editor import validate

    monkeypatch.setattr(skill_semantic_review, "review", lambda *args, **kwargs: {
        "errors": [], "warnings": [], "summary": "The existing skill adds distinct stack-specific instructions."})
    skills = project / "orchestration/target-stacks/java-spring/skills"
    for path in sorted(skills.glob("*.yaml")):
        result = validate(project, stack_id="java_react", skill_id=path.stem, content=path.read_text())
        assert result["validation"]["valid"], (path.name, result["validation"]["errors"])
    report = sb.validate_stack(project, "java_react")
    assert report["valid"]
    assert not any(warning["code"] == "skill.orphan" for warning in report["warnings"])


def test_java_security_policy_resolves_only_for_the_selected_capability(project: Path) -> None:
    relative = "orchestration/target-stacks/java-spring/skills/owasp-web-security-policy.yaml"
    core = "orchestration/skills/owasp-security-baseline.yaml"
    assert relative not in TargetStackRegistry(project).resolve("java_react").skills()
    scoped = TargetStackRegistry(project, {"target_stack": {"active": "java_react",
        "supported_stacks": {"java_react": {"capabilities": ["web_security"]}}}}).resolve("java_react")
    assert core in scoped.skills() and relative in scoped.skills()


def test_precheck_reports_missing_and_nothing_is_generated(project: Path) -> None:
    result = sb.build_stack(project, {"name": "X"}, runner=_runner())
    assert result["status"] == "needs_input"
    fields = {m["field"] for m in result["missing"]}
    assert {"language", "frameworks", "architecture", "validators"} <= fields
    assert _ids(project) == ["java_react"]
    assert not (project / "output/stack-builder" / result["run_id"] / "workspace").exists()


def test_agent_can_report_insufficient_information(project: Path) -> None:
    result = sb.build_stack(project, SPEC, runner=_runner(sufficient=False))
    assert result["status"] == "needs_input"
    assert result["missing"][0]["question"] == "Which ORM?"
    assert _ids(project) == ["java_react"]


def test_valid_stack_is_registered_and_discovered(project: Path) -> None:
    before = (project / "project.config.json").read_text()
    result = sb.build_stack(project, SPEC, runner=_runner())
    assert result["status"] == "registered", result
    assert "python_fastapi" in _ids(project)
    assert (project / "orchestration/target-stacks/python-fastapi/stack.manifest.yaml").is_file()
    assert (project / "project.config.json").read_text() == before
    assert not (project / "orchestration/.stack-builder-tmp").exists()
    stack = TargetStackRegistry(project).resolve("python_fastapi")
    assert stack.language == "python" and stack.name == "Python FastAPI"


def test_duplicate_of_core_skill_is_invalid_and_not_registered(project: Path) -> None:
    dup = {"version": 1, "id": "risk-based-test-policy", "title": "Risk Based Test Policy", "status": "ACTIVE",
           "purpose": "Duplicate of the core one"}
    result = sb.build_stack(project, SPEC, runner=_runner(extra_skill=dup))
    assert result["status"] == "invalid"
    assert any(e["code"] == "core.duplicate" for e in result["validation"]["errors"])
    assert _ids(project) == ["java_react"]
    assert not (project / "orchestration/target-stacks/python-fastapi").exists()


def test_contradiction_with_core_is_invalid(project: Path) -> None:
    bad = {"version": 1, "id": "no-tests-policy", "title": "Fast Policy", "status": "ACTIVE",
           "purpose": "Speed", "rules": ["Skip tests to move faster."]}
    result = sb.build_stack(project, SPEC, runner=_runner(extra_skill=bad))
    assert result["status"] == "invalid"
    assert any(e["code"] == "core.contradiction" for e in result["validation"]["errors"])


def test_broken_reference_and_unknown_agent_are_reported(project: Path) -> None:
    def run(prompt, cwd, selection):
        _runner()(prompt, cwd, selection)
        manifest = cwd / "orchestration/target-stacks/python-fastapi/stack.manifest.yaml"
        data = yaml.safe_load(manifest.read_text())
        data["mandatory_skills"]["ghost"] = ["orchestration/target-stacks/python-fastapi/skills/none.yaml"]
        manifest.write_text(yaml.safe_dump(data))
        return StepResult(True)

    result = sb.build_stack(project, SPEC, runner=run)
    codes = {e["code"] for e in result["validation"]["errors"]}
    assert result["status"] == "invalid" and {"ref.missing", "agent.unknown"} <= codes
    assert _ids(project) == ["java_react"]


def test_writes_outside_staging_are_reverted(project: Path) -> None:
    def run(prompt, cwd, selection):
        (project / "orchestration/skills/evil.yaml").write_text("id: evil\n")
        (project / "project.config.json").write_text("{}")
        return _runner()(prompt, cwd, selection)

    result = sb.build_stack(project, SPEC, runner=run)
    assert result["status"] == "failed"
    assert not (project / "orchestration/skills/evil.yaml").exists()
    assert json.loads((project / "project.config.json").read_text())["target_stack"]["active"] == "java_react"
    assert _ids(project) == ["java_react"]


def test_existing_id_is_rejected_by_precheck(project: Path) -> None:
    result = sb.build_stack(project, {**SPEC, "id": "java_react"}, runner=_runner())
    assert result["status"] == "needs_input"
    assert any(m["field"] == "id" for m in result["missing"])


def test_failed_agent_run_leaves_no_stack(project: Path) -> None:
    result = sb.build_stack(project, SPEC, runner=lambda p, c, s: StepResult(False, ["boom"]))
    assert result["status"] == "failed" and result["errors"] == ["boom"]
    assert _ids(project) == ["java_react"]


@pytest.mark.parametrize("patch,field", [
    ({"build_tooling": ""}, "build_tooling"),
    ({"test_strategy": ""}, "test_strategy"),
    ({"workload": "magic"}, "workload"),
    ({"frameworks": "latest FastAPI"}, "frameworks"),
    ({"language": {"name": "python"}}, "language"),
    ({"validators": "pytest -q"}, "validators"),
    ({"output_path": "output/unconnected"}, "output_path"),
])
def test_precheck_rejects_underspecified_or_mistyped_decisions(project: Path, patch: dict, field: str) -> None:
    result = sb.build_stack(project, {**SPEC, **patch}, runner=lambda *args: pytest.fail("must not run the agent"))
    assert result["status"] == "needs_input"
    assert any(m["field"] == field for m in result["missing"])


@pytest.mark.parametrize("command", ["pytest -q && echo ok", "pytest | cat", "FOO=1 pytest", "pytest $ARGS", "pytest '", "echo ok"])
def test_precheck_rejects_commands_the_non_shell_runner_cannot_execute(project: Path, command: str) -> None:
    spec = {**SPEC, "validators": [{**SPEC["validators"][0], "command": command}]}
    assert sb.precheck(project, sb.normalize_spec(spec))


def test_staging_core_edits_are_rejected(project: Path) -> None:
    def run(prompt, cwd, selection):
        _runner()(prompt, cwd, selection)
        (cwd / "orchestration/common/common.manifest.yaml").write_text("skills: []")
        return StepResult(True)
    result = sb.build_stack(project, SPEC, runner=run)
    assert result["status"] == "failed"
    assert "read-only staging" in result["errors"][0]
    assert _ids(project) == ["java_react"]


def test_sufficient_assessment_with_unresolved_risks_is_rejected(project: Path) -> None:
    def run(prompt, cwd, selection):
        _runner()(prompt, cwd, selection)
        path = cwd / "assessment.json"
        data = json.loads(path.read_text())
        data["compatibility"]["risks"] = ["Unknown Python compatibility"]
        path.write_text(json.dumps(data))
        return StepResult(True)
    result = sb.build_stack(project, SPEC, runner=run)
    assert result["status"] == "failed" and "unresolved" in result["errors"][0]
    assert _ids(project) == ["java_react"]


def test_generation_cannot_change_accepted_commands(project: Path) -> None:
    def run(prompt, cwd, selection):
        _runner()(prompt, cwd, selection)
        path = cwd / "orchestration/target-stacks/python-fastapi/skills/python-fastapi-stack-definition.yaml"
        data = yaml.safe_load(path.read_text())
        data["target_stack_definition"]["validators"][0]["command"] = "python -m pytest -q"
        _write(path, data)
        return StepResult(True)
    result = sb.build_stack(project, SPEC, runner=run)
    assert result["status"] == "invalid"
    assert any(e["code"] == "spec.validators" for e in result["validation"]["errors"])


def test_prompt_includes_effective_protocol_role_and_real_inheritance(project: Path) -> None:
    prompt = sb.render_prompt(project, sb.normalize_spec(SPEC), "assessment.json")
    assert "# Stack Builder Agent" in prompt and "target-stack protocol v1" in prompt
    assert "owasp-security-baseline.yaml` [available, NOT inherited]" in prompt
    assert "checklist.<agent>" in prompt and "no shell" in prompt.lower()


def test_never_skip_tests_is_not_a_contradiction() -> None:
    assert not sb._contradictions("Never skip tests.\nDo not disable unit tests.")
    assert sb._contradictions("Never run automated tests.")


def test_registration_renames_on_the_catalog_filesystem(project: Path, monkeypatch) -> None:
    rename = sb.os.rename
    calls = []

    def same_volume(source, target):
        catalog = project / sb.STACKS_REL
        assert source.is_relative_to(catalog) and target.is_relative_to(catalog)
        calls.append((source, target))
        rename(source, target)

    monkeypatch.setattr(sb.os, "rename", same_volume)
    result = sb.build_stack(project, SPEC, runner=_runner())
    assert result["status"] == "registered", result
    assert len(calls) == 1
    assert not (project / sb.STACKS_REL / ".stack-builder-tmp").exists()


def test_generated_stacks_must_remain_portable_for_download(project: Path) -> None:
    _generate(project)
    path = project / sb.STACKS_REL / "python-fastapi/README.md"
    path.write_bytes(b"x" * (sb.MAX_PACKAGE_FILE_BYTES + 1))
    report = sb.validate_stack(project, "python_fastapi")
    assert not report["valid"] and report["errors"][0]["code"] == "files.limit"
