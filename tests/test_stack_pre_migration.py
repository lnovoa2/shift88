from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import headless_engine
import pytest
import stack_pre_migration as spm
import yaml
from headless_engine import HeadlessMigrator, ModuleRef, SubmoduleRef

ROOT = Path(__file__).resolve().parents[1]

DDL = """
-- CREATE TABLE IGNORED_LINE (ID NUMBER);
/* CREATE TABLE IGNORED_BLOCK (ID NUMBER); */
CREATE TABLE SALES.T_ORDER (ID NUMBER PRIMARY KEY);
create or replace force view "SALES"."V_ORDER" as select * from SALES.T_ORDER;
CREATE SEQUENCE SALES.SQ_ORDER INCREMENT BY 1;
CREATE UNIQUE INDEX SALES.IX_ORDER ON SALES.T_ORDER (ID);
CREATE GLOBAL TEMPORARY TABLE SALES.TMP_ORDER (ID NUMBER);
ALTER SESSION SET CURRENT_SCHEMA = OTHER;
CREATE TABLE T_LOOKUP (CODE VARCHAR2(3) PRIMARY KEY);
"""


def _project(tmp_path: Path, ddl: str = DDL, default_schema: str = "APP") -> Path:
    (tmp_path / "input" / "db").mkdir(parents=True)
    (tmp_path / "input" / "db" / "schema.sql").write_text(ddl, encoding="utf-8")
    (tmp_path / "project.config.json").write_text(
        json.dumps({"database": {"default_schema": default_schema}}), encoding="utf-8")
    return tmp_path


def _task(tmp_path: Path, **overrides) -> spm.PreMigrationTask:
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text(yaml.safe_dump({"prompt": "Map {{ unit_label }} into {{ staging_dir }}:\n{{ objects }}\n"}), encoding="utf-8")
    values = dict(
        id="schema-data-libraries", title="Schema data libraries", detector="ddl_schemas", agent="backend",
        recipe=recipe, unit_name="{unit_key}-data", staging_dir="{task_id}/{unit_name}",
        promote_to="migrated_libraries", validate="mvn -B install", install="mvn -B -q install -DskipTests",
        installed_check="maven_local_repository", required_kinds=["TABLE", "VIEW"],
        declaration_glob="src/main/java/**/*.java",
        declaration_pattern=r'@Table\s*\([^)]*?\bname\s*=\s*"(?P<name>(?:\\"|[^"])+)"',
        inventory_file="SCHEMA-INVENTORY.md", exclude_on_promote=["target"], max_attempts=2,
    )
    values.update(overrides)
    return spm.PreMigrationTask(**values)


def _paths(root: Path) -> SimpleNamespace:
    return SimpleNamespace(generated_root=root / "output" / "generated", migrated_libraries=root / "input" / "libs")


def _write_entities(staging: Path, names: list[str]) -> None:
    package = staging / "src" / "main" / "java" / "com" / "acme" / "data"
    package.mkdir(parents=True, exist_ok=True)
    for name in names:
        (package / f"{name}.java").write_text(f'@Entity\n@Table(name = "{name}", schema = "SALES")\nclass {name} {{}}\n', encoding="utf-8")
    (staging / "pom.xml").write_text(
        "<project><groupId>com.acme</groupId><artifactId>sales-data</artifactId><version>1.0.0</version></project>",
        encoding="utf-8")
    (staging / "target").mkdir(exist_ok=True)
    (staging / "target" / "sales-data-1.0.0.jar").write_text("jar", encoding="utf-8")


class Recorder:
    def __init__(self, agent=None, shell_rc=None):
        self.prompts: list[str] = []
        self.shell_calls: list[tuple[str, Path]] = []
        self.events: list[tuple[str, dict]] = []
        self.logs: list[str] = []
        self.snapshots: list[dict] = []
        self.agent = agent or (lambda prompt: 0)
        self.shell_rc = shell_rc or (lambda command, cwd: 0)

    def hooks(self) -> spm.PreMigrationHooks:
        return spm.PreMigrationHooks(
            run_agent=lambda agent, prompt, label: self.prompts.append(prompt) or self.agent(prompt),
            log=self.logs.append,
            event=lambda name, **extra: self.events.append((name, extra)),
            run_shell=lambda command, cwd: self.shell_calls.append((command, cwd)) or (self.shell_rc(command, cwd), "build log"),
            progress=self.snapshots.append,
        )


def test_parse_ddl_objects_honours_qualifiers_switches_and_comments() -> None:
    found = [(schema, obj.kind, obj.name) for schema, obj in spm.parse_ddl_objects(DDL, "APP", "input/db/schema.sql")]
    assert found == [
        ("SALES", "TABLE", "T_ORDER"),
        ("SALES", "VIEW", "V_ORDER"),
        ("SALES", "SEQUENCE", "SQ_ORDER"),
        ("SALES", "TABLE", "TMP_ORDER"),
        ("OTHER", "TABLE", "T_LOOKUP"),
    ]
    unqualified = spm.parse_ddl_objects("CREATE TABLE T_X (ID INT);", "APP", "x.sql")
    assert [(schema, obj.name) for schema, obj in unqualified] == [("APP", "T_X")]


def test_detect_ddl_schemas_groups_units_and_respects_no_database_sentinel(tmp_path: Path) -> None:
    root = _project(tmp_path)
    units = spm.detect_ddl_schemas(root, json.loads((root / "project.config.json").read_text()))
    assert [(unit.key, unit.label, len(unit.objects)) for unit in units] == [("other", "OTHER", 1), ("sales", "SALES", 4)]
    assert units[1].evidence == ["input/db/schema.sql"]

    (root / "input" / "db" / "none.db").write_text("", encoding="utf-8")
    assert spm.detect_ddl_schemas(root, {}) == []


def test_complete_unit_is_built_checked_and_promoted_to_input_libs(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path, DDL.split("ALTER SESSION")[0])
    task = _task(tmp_path)
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [task])
    staging = root / "output" / "generated" / task.id / "sales-data"
    recorder = Recorder(agent=lambda prompt: _write_entities(staging, ["T_ORDER", "V_ORDER", "TMP_ORDER"]) or 0)

    assert spm.run_stack_pre_migration(root, _paths(root), {}, recorder.hooks()) is True

    promoted = root / "input" / "libs" / "sales-data"
    assert (promoted / "pom.xml").is_file()
    assert not (promoted / "target").exists()
    marker = json.loads((promoted / spm.PROMOTION_MARKER).read_text())
    assert marker["schema"] == "SALES" and marker["objects"] == 4 and marker["evidence"] == ["input/db/schema.sql"]
    sources = "src/main/java/com/acme/data/T_ORDER.java"
    assert (staging / sources).read_text() == (promoted / sources).read_text()  # sources stay in output
    assert not (staging / spm.PROMOTION_MARKER).exists()
    assert recorder.shell_calls == [("mvn -B install", staging)]
    assert "T_ORDER" in recorder.prompts[0] and "SQ_ORDER" in recorder.prompts[0] and "NON-INTERACTIVE" in recorder.prompts[0]
    assert [name for name, _ in recorder.events] == ["pre_migration_started", "pre_migration_unit_promoted", "pre_migration_completed"]


def test_missing_objects_are_fed_back_and_block_the_migration(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path, DDL.split("ALTER SESSION")[0])
    task = _task(tmp_path)
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [task])
    staging = root / "output" / "generated" / task.id / "sales-data"
    recorder = Recorder(agent=lambda prompt: _write_entities(staging, ["T_ORDER"]) or 0)

    assert spm.run_stack_pre_migration(root, _paths(root), {}, recorder.hooks()) is False

    assert len(recorder.prompts) == 2
    assert "PREVIOUS ATTEMPT REJECTED" in recorder.prompts[1]
    assert "VIEW V_ORDER" in recorder.prompts[1] and "TABLE TMP_ORDER" in recorder.prompts[1]
    assert not (root / "input" / "libs").exists()
    assert staging.is_dir()
    report = root / "output" / "generated" / "reports" / "pre-migration" / task.id / "sales-data.md"
    assert "V_ORDER" in report.read_text()
    assert recorder.events[-1][0] == "pre_migration_unit_failed"


def test_gap_records_and_build_retries_complete_the_unit(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path, DDL.split("ALTER SESSION")[0])
    task = _task(tmp_path)
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [task])
    staging = root / "output" / "generated" / task.id / "sales-data"

    def agent(prompt: str) -> int:
        _write_entities(staging, ["T_ORDER", "V_ORDER"])
        (staging / "SCHEMA-INVENTORY.md").write_text("| TMP_ORDER | TABLE | - | NEEDS_REVIEW: no key |\n", encoding="utf-8")
        return 0

    builds = iter([1, 0])
    recorder = Recorder(agent=agent, shell_rc=lambda command, cwd: next(builds))

    assert spm.run_stack_pre_migration(root, _paths(root), {}, recorder.hooks()) is True
    assert "`mvn -B install` failed (exit 1)" in recorder.prompts[1]
    assert (root / "input" / "libs" / "sales-data" / "SCHEMA-INVENTORY.md").is_file()


def test_skipped_unit_promoted_by_sem_republishes_its_sources(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path, DDL.split("ALTER SESSION")[0])
    task = _task(tmp_path)
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [task])
    promoted = root / "input" / "libs" / "sales-data"
    _write_entities(promoted, ["T_ORDER"])
    (promoted / spm.PROMOTION_MARKER).write_text("{}", encoding="utf-8")
    published = root / "output" / "generated" / task.id / "sales-data"
    published.mkdir(parents=True)
    (published / "stale.txt").write_text("old", encoding="utf-8")
    monkeypatch.setattr(spm, "INSTALLED_CHECKS", {**spm.INSTALLED_CHECKS, task.installed_check: lambda _d: True})
    recorder = Recorder(agent=lambda prompt: pytest.fail("a promoted unit is never regenerated"))

    assert spm.run_stack_pre_migration(root, _paths(root), {}, recorder.hooks(), task_id=task.id) is True

    assert (published / "src/main/java/com/acme/data/T_ORDER.java").is_file() and (published / "pom.xml").is_file()
    assert not (published / "stale.txt").exists() and not (published / spm.PROMOTION_MARKER).exists()
    assert not (published / "target").exists()
    assert (promoted / spm.PROMOTION_MARKER).is_file()
    assert recorder.snapshots[-1]["units"][0]["state"] == "skipped"
    assert f"sources in {published}" in recorder.snapshots[-1]["units"][0]["detail"]


def test_run_start_reinstalls_and_republishes_only_sem_promoted_units(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path, DDL.split("ALTER SESSION")[0])
    task = _task(tmp_path)
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [task])
    promoted = root / "input" / "libs" / "sales-data"
    _write_entities(promoted, ["T_ORDER"])
    (promoted / spm.PROMOTION_MARKER).write_text(json.dumps({"task": task.id, "unit": "sales-data", "schema": "SALES"}), encoding="utf-8")
    customer = root / "input" / "libs" / "customer-data"
    _write_entities(customer, ["T_CUSTOMER"])
    repository = tmp_path / "m2"
    monkeypatch.setenv("SEM_MAVEN_LOCAL_REPOSITORY", str(repository))
    calls: list[tuple[str, Path]] = []
    logs: list[str] = []

    def shell(command: str, cwd: Path) -> tuple[int, str]:
        calls.append((command, cwd))
        return 0, ""

    assert spm.prepare_promoted_units(root, _paths(root), {}, logs.append, shell) is True
    published = root / "output" / "generated" / task.id / "sales-data"
    assert [command for command, _ in calls] == ["mvn -B -q install -DskipTests"]
    assert (published / "pom.xml").is_file() and not (published / spm.PROMOTION_MARKER).exists()
    assert not (root / "output" / "generated" / task.id / "customer-data").exists()

    installed = repository / "com" / "acme" / "sales-data" / "1.0.0" / "sales-data-1.0.0.pom"
    installed.parent.mkdir(parents=True)
    installed.write_text("<project/>", encoding="utf-8")
    (published / "pom.xml").unlink()
    calls.clear()
    assert spm.prepare_promoted_units(root, _paths(root), {}, logs.append, shell) is True
    assert calls == [] and not (published / "pom.xml").exists()  # existing published sources are left alone

    installed.unlink()
    assert spm.prepare_promoted_units(root, _paths(root), {}, logs.append, lambda command, cwd: (1, "boom")) is False


def test_start_is_blocked_when_promoted_units_cannot_be_prepared(migrator, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(migrator, "_prepare_pre_migration_units", lambda: calls.append("prepare") or False)
    monkeypatch.setattr(migrator, "_run_submodule", lambda *_a: pytest.fail("no submodule runs without its data libraries"))
    assert migrator.start(auto_continue=False) == 2
    assert calls == ["prepare"]


def test_promoted_unit_is_skipped_and_reinstalled_only_when_missing(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path, DDL.split("ALTER SESSION")[0])
    task = _task(tmp_path)
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [task])
    promoted = root / "input" / "libs" / "sales-data"
    _write_entities(promoted, ["T_ORDER"])
    repository = tmp_path / "m2"
    monkeypatch.setenv("SEM_MAVEN_LOCAL_REPOSITORY", str(repository))
    recorder = Recorder(agent=lambda prompt: pytest.fail("a promoted unit is never regenerated"))

    assert spm.run_stack_pre_migration(root, _paths(root), {}, recorder.hooks()) is True
    assert [command for command, _ in recorder.shell_calls] == ["mvn -B -q install -DskipTests"]
    assert recorder.shell_calls[0][1] != promoted  # built in a temporary copy, never inside input/libs
    assert ("pre_migration_unit_skipped", {"task": task.id, "unit": "sales-data", "path": str(promoted)}) in recorder.events
    assert not (root / "output" / "generated" / task.id).exists()  # customer libraries are never published

    installed = repository / "com" / "acme" / "sales-data" / "1.0.0" / "sales-data-1.0.0.pom"
    installed.parent.mkdir(parents=True)
    installed.write_text("<project/>", encoding="utf-8")
    recorder.shell_calls.clear()
    assert spm.run_stack_pre_migration(root, _paths(root), {}, recorder.hooks()) is True
    assert recorder.shell_calls == []


def test_without_ddl_nothing_runs(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path, "-- no statements\n")
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [_task(tmp_path)])
    recorder = Recorder(agent=lambda prompt: pytest.fail("no unit, no agent"))
    assert spm.run_stack_pre_migration(root, _paths(root), {}, recorder.hooks()) is True
    assert recorder.events == []


@pytest.mark.parametrize("stack_id", ["java_react"])
def test_java_stacks_declare_the_schema_data_library_pre_migration(stack_id: str) -> None:
    config = json.loads((ROOT / "project.config.json").read_text(encoding="utf-8"))
    config["target_stack"] = {"active": stack_id}
    tasks = spm.load_tasks(ROOT, config)
    assert [task.id for task in tasks] == ["schema-data-libraries"]
    task = tasks[0]
    assert task.detector == "ddl_schemas" and task.promote_to == "migrated_libraries"
    assert task.recipe.is_file() and all((ROOT / skill).is_file() for skill in task.skills)
    assert any(skill.endswith("schema-data-library-policy.yaml") for skill in task.skills)
    pattern = re.compile(task.declaration_pattern, re.IGNORECASE | re.DOTALL)
    assert pattern.search('@Table(name = "T_ORDER", schema = "SALES")').group("name") == "T_ORDER"
    assert pattern.search('@Table(schema = "SALES", name = "\\"Mixed\\"")').group("name") == '\\"Mixed\\"'
    prompt = yaml.safe_load(task.recipe.read_text(encoding="utf-8"))["prompt"]
    for token in ("{{ objects }}", "{{ staging_dir }}", "{{ inventory_file }}", "{{ gap_marker }}", "{{ skills }}"):
        assert token in prompt


def test_schema_data_library_policy_points_ddl_schemas_to_pre_migration() -> None:
    policy = yaml.safe_load((ROOT / "orchestration/target-stacks/java-spring/skills/schema-data-library-policy.yaml").read_text())
    sdl005 = next(rule["requirement"] for rule in policy["rules"] if rule["id"] == "SDL-005")
    assert "schema-data-libraries" in sdl005 and "input/libs/<schema-key>-data" in sdl005
    assert any("BLOCKED task pack" in item for item in policy["checklist"]["analyst"])


MODULE = ModuleRef("Test Module", code="TEST", directory="02-Test Module")
SUBMODULE = SubmoduleRef("First Flow", "First Flow")


@pytest.fixture
def migrator(tmp_path: Path, monkeypatch) -> HeadlessMigrator:
    runtime = tmp_path / "runtime.yaml"
    runtime.write_text(yaml.safe_dump({
        "paths": {
            "documentation": str(tmp_path / "input" / "documentation"),
            "output_root": str(tmp_path / "output"),
            "state_root": str(tmp_path / "state"),
        },
        "launcher": {"workflow_agents": {"prepare": "analyst", "implement": ["backend"], "qa": "validator", "fix": "fix"}},
    }), encoding="utf-8")
    monkeypatch.setenv("SEM_RUNTIME_CONFIG", str(runtime))
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "github_pat_" + "T" * 30)
    instance = HeadlessMigrator(tmp_path)
    monkeypatch.setattr(instance, "_resolve_start_target", lambda *_a: (MODULE, SUBMODULE))
    monkeypatch.setattr(instance, "_ai_runtime_configuration_errors", lambda: [])
    monkeypatch.setattr(instance, "_enforce_input_coherence", lambda: None)
    monkeypatch.setattr(headless_engine, "WorkspaceValidator", lambda _p: SimpleNamespace(validate=lambda: SimpleNamespace(ok=True)))
    for name in ("_write_stack_marker", "_codegraph_reset_if_clean_slate"):
        monkeypatch.setattr(instance, name, lambda: None)
    for name in ("_prepare_stack_environment", "_prepare_output_git"):
        monkeypatch.setattr(instance, name, lambda: True)
    monkeypatch.setattr(instance, "_publish_output_git", lambda *_a: None)
    monkeypatch.setattr(headless_engine, "run_logrotate", lambda: None)
    return instance


def _write_plan(root: Path, tmp_path: Path, monkeypatch) -> dict:
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [_task(tmp_path)])
    if not (root / "input" / "db").exists():
        _project(root, DDL.split("ALTER SESSION")[0])
    plan = spm.write_plan(root, {})
    assert plan is not None
    return plan


def _document(root: Path) -> None:
    module_dir = root / "input" / "documentation" / MODULE.directory
    module_dir.mkdir(parents=True, exist_ok=True)
    (module_dir / f"{SUBMODULE.stem}.md").write_text("# First Flow\n", encoding="utf-8")


def test_validation_plan_groups_every_unit_of_a_task_in_one_submodule(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path)
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [_task(tmp_path)])
    plan = spm.write_plan(root, {})
    assert plan["module"] == {"directory": spm.PLAN_MODULE_DIRECTORY, "title": spm.PLAN_MODULE_TITLE}
    [submodule] = plan["submodules"]
    assert (submodule["task"], submodule["stem"], submodule["title"]) == (
        "schema-data-libraries", "01-Schema-data-libraries", "Schema data libraries")
    assert [(unit["unit"], unit["schema"], unit["objects"]) for unit in submodule["units"]] == [
        ("other-data", "OTHER", 1), ("sales-data", "SALES", 4)]
    assert spm.load_plan(root) == plan
    assert "2 unit(s): other-data, sales-data" in spm.plan_summary(plan)

    (root / "input" / "db" / "none.db").write_text("", encoding="utf-8")
    assert spm.write_plan(root, {}) is None
    assert spm.load_plan(root) is None and not (root / spm.PLAN_RELATIVE).exists()


def test_progress_snapshots_follow_each_library(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path, DDL.split("ALTER SESSION")[0])
    task = _task(tmp_path)
    monkeypatch.setattr(spm, "load_tasks", lambda *_a: [task])
    staging = root / "output" / "generated" / task.id / "sales-data"
    builds = iter([1, 0])
    recorder = Recorder(agent=lambda prompt: _write_entities(staging, ["T_ORDER", "V_ORDER", "TMP_ORDER"]) or 0,
                        shell_rc=lambda command, cwd: next(builds))

    assert spm.run_stack_pre_migration(root, _paths(root), {}, recorder.hooks(), task_id=task.id) is True

    states = [(snap["state"], snap["units"][0]["state"], snap["units"][0]["attempt"]) for snap in recorder.snapshots]
    assert states == [
        ("running", "pending", 0), ("running", "generating", 1), ("running", "building", 1),
        ("running", "generating", 2), ("running", "building", 2), ("running", "promoted", 2), ("completed", "promoted", 2),
    ]
    assert recorder.snapshots[3]["units"][0]["detail"].startswith("previous attempt rejected: `mvn -B install` failed")
    assert recorder.snapshots[-1]["units"][0]["schema"] == "SALES"
    assert spm.run_stack_pre_migration(root, _paths(root), {}, recorder.hooks(), task_id="unknown") is False


def test_validated_plan_is_the_first_module_and_the_first_pending_submodule(migrator, tmp_path: Path, monkeypatch) -> None:
    _document(tmp_path)
    _write_plan(tmp_path, tmp_path, monkeypatch)
    modules = migrator.modules()
    assert [module.directory for module in modules] == [spm.PLAN_MODULE_DIRECTORY, MODULE.directory]
    assert [(sub.stem, sub.title) for sub in migrator.submodules(modules[0])] == [
        ("01-Schema-data-libraries", "Schema data libraries")]
    module, submodule = migrator.first_pending()
    assert (module.title, submodule.stem) == (spm.PLAN_MODULE_TITLE, "01-Schema-data-libraries")
    assert migrator.completion_data()["total"] == 2
    [command] = migrator._submodule_plan(module, submodule)
    assert command.argv == [headless_engine.PRE_MIGRATION_COMMAND] and command.agent_key == "qa-fix-loop"


@pytest.mark.parametrize("ready", [True, False])
def test_start_runs_the_pending_pre_migration_submodule_first(migrator, tmp_path: Path, monkeypatch, ready: bool) -> None:
    _document(tmp_path)
    _write_plan(tmp_path, tmp_path, monkeypatch)
    captured: dict = {}

    def fake_run(project_root, paths, config, hooks, task_id=""):
        captured["task_id"] = task_id
        captured["rc"] = hooks.run_agent("backend", "PRE-MIGRATION PROMPT", "backend · pre-migration sales-data (1/3)")
        hooks.phase("pre-migration · schema-data-libraries · sales-data (1/3)")
        hooks.progress({"task": task_id, "state": "running", "units": [{"unit": "sales-data", "state": "generating"}]})
        return ready

    monkeypatch.setattr(spm, "run_stack_pre_migration", fake_run)
    monkeypatch.setattr(migrator, "_agent_command", lambda agent, module, submodule, prompt=None: ["agent", agent, module, submodule, prompt])
    monkeypatch.setattr(migrator, "_run_command", lambda argv, label, agent, module, submodule: captured.setdefault("call", (argv, agent, module, submodule)) and 0)

    assert migrator.start(auto_continue=False) == (0 if ready else 2)

    assert captured["task_id"] == "schema-data-libraries"
    assert captured["call"] == (["agent", "backend", "", "", "PRE-MIGRATION PROMPT"], "backend", "", "")
    state = migrator._read_json(migrator.current_state_path)
    assert (state["module"], state["submodule"]) == (spm.PLAN_MODULE_DIRECTORY, "01-Schema-data-libraries")
    assert state["pre_migration"]["units"][0]["unit"] == "sales-data"
    assert state["status"] == ("passed" if ready else "failed")
    done = migrator._is_done(spm.PLAN_MODULE_DIRECTORY, "01-Schema-data-libraries", "qa-fix-loop")
    assert done is ready
    if ready:
        assert all(migrator._is_done(spm.PLAN_MODULE_DIRECTORY, "01-Schema-data-libraries", agent)
                   for agent in ("analyst", "backend", "validator", "fix"))
        assert migrator._pre_migration_first(MODULE, SUBMODULE) == (MODULE, SUBMODULE)
        assert migrator.first_pending()[0].directory == MODULE.directory
