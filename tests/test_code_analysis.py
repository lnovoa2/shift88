"""Code analysis (Code2Doc as a product feature): availability, resume and failures."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import code_analysis as ca  # noqa: E402
from agent_step import AgentSelection, StepResult  # noqa: E402


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    (tmp_path / "project.config.json").write_text("{}", encoding="utf-8")
    return tmp_path


def _code(root: Path) -> None:
    (root / "input/code").mkdir(parents=True)
    (root / "input/code/App.java").write_text("class App {}", encoding="utf-8")


def _docs(root: Path) -> None:
    (root / "input/documentation").mkdir(parents=True, exist_ok=True)
    (root / "input/documentation/guide.md").write_text("# Guide\n\nbody\n", encoding="utf-8")


def test_availability_none(project: Path) -> None:
    a = ca.availability(project)
    assert a["state"] == "none" and not a["can_start"] and a["reason"]


def test_availability_code(project: Path) -> None:
    _code(project)
    a = ca.availability(project)
    assert a["state"] == "code" and a["can_start"]


def test_availability_docs_wins(project: Path) -> None:
    _code(project)
    _docs(project)
    assert ca.availability(project)["state"] == "docs"


def test_run_blocked_without_code(project: Path) -> None:
    state = ca.run_analysis(project)
    assert state["status"] == "blocked" and state["errors"]


def test_run_resumes_and_fails_cleanly(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _code(project)
    sel = AgentSelection("copilot", "copilot", "m", "m", {"command": ["x"]}, [])
    monkeypatch.setattr(ca, "resolve_selection", lambda root, **kw: sel)
    prompts: list[str] = []

    def fake_agent(root, prompt, cwd, selection, **kw):
        prompts.append(prompt)
        out = ca.output_modules_dir(project)
        out.mkdir(parents=True, exist_ok=True)
        (out / ca.ROOT_JSON_NAME).write_text(json.dumps({"modules": [{"title": "Billing"}]}), encoding="utf-8")
        (out / ca.ROOT_MD_NAME).write_text("# Modules\n", encoding="utf-8")
        return StepResult(True)

    monkeypatch.setattr(ca, "run_agent_prompt", fake_agent)
    # Step 1 succeeds, step 2 fails because the agent never writes the submodule json.
    monkeypatch.setattr(ca, "_STEP_FUNCS", {**ca._STEP_FUNCS,
                        "submodules": lambda *a: StepResult(False, ["no submodules"])})
    state = ca.run_analysis(project)
    assert state["status"] == "failed"
    steps = {s["id"]: s["status"] for s in state["steps"]}
    assert steps["modules"] == "passed" and steps["submodules"] == "failed"
    assert "OUTPUT ROOT" in prompts[0].upper() or "output/analysis" in prompts[0]
    assert ca.read_state(project)["status"] == "failed"

    # Every full start regenerates from scratch: step 1 runs again.
    n = len(prompts)
    ca.run_analysis(project)
    assert len(prompts) == n + 1
    assert ca.list_runs(project)


def test_clean_removes_output_and_only_published_items(project: Path) -> None:
    _code(project)
    _docs(project)
    out = ca.output_modules_dir(project)
    (out / "02-Billing").mkdir(parents=True)
    (out / "02-Billing/doc.md").write_text("# Billing\n", encoding="utf-8")
    ca._save(project, {**ca.idle_state(), "status": "passed"})
    assert ca.publish(project)["ok"]
    assert (project / "input/documentation/02-Billing/doc.md").is_file()
    assert ca.clean(project)["ok"]
    assert not (project / "input/documentation/02-Billing").exists()
    assert (project / "input/documentation/guide.md").is_file()
    assert not ca.analysis_root(project).exists()


def test_publish_replaces_existing_entries(project: Path) -> None:
    _code(project)
    out = ca.output_modules_dir(project)
    (out / "02-Billing").mkdir(parents=True)
    (out / "02-Billing/doc.md").write_text("new\n", encoding="utf-8")
    old = project / "input/documentation/02-Billing"
    old.mkdir(parents=True)
    (old / "doc.md").write_text("old\n", encoding="utf-8")
    (old / "stale.md").write_text("stale\n", encoding="utf-8")
    ca._save(project, {**ca.idle_state(), "status": "passed"})
    warn = ca.publish(project)
    assert not warn["ok"] and warn["code"] == "would_replace" and warn["replaced"] == ["02-Billing"]
    assert (old / "doc.md").read_text(encoding="utf-8") == "old\n"
    index = project / "pre-migration/documentation-index"
    index.mkdir(parents=True, exist_ok=True)
    (index / "canonical-model.json").write_text("{}", encoding="utf-8")
    result = ca.publish(project, replace=True)
    assert result["ok"] and result["replaced"] == ["02-Billing"] and result["validation_reset"]
    assert not (index / "canonical-model.json").exists()
    assert (old / "doc.md").read_text(encoding="utf-8") == "new\n"
    assert not (old / "stale.md").exists()


def test_resume_keeps_finished_steps_and_start_restarts(project: Path) -> None:
    _code(project)
    out = ca.output_modules_dir(project)
    out.mkdir(parents=True)
    (out / "keep.md").write_text("x\n", encoding="utf-8")
    steps = ca._fresh_steps()
    steps[0]["status"] = "passed"
    ca._save(project, {**ca.idle_state(), "status": "stopped", "steps": steps})
    assert ca.can_resume(project)
    ca._save(project, {**ca.idle_state(), "status": "stopped"})
    assert not ca.can_resume(project)


def test_spec_with_slash_in_title_is_flattened(tmp_path: Path) -> None:
    folder = tmp_path / "02-Mod"
    nested = folder / "03-Eclipse" / "WebLogic Project Definition.md"
    nested.parent.mkdir(parents=True)
    nested.write_text("# spec\n", encoding="utf-8")
    assert ca._collect_spec(folder, "Eclipse/WebLogic Project Definition", 0)
    assert (folder / "03-Eclipse-WebLogic Project Definition.md").is_file()
    assert not (folder / "03-Eclipse").exists()
    assert not ca._collect_spec(folder, "Other", 10**12)


def test_stale_nested_spec_is_adopted(tmp_path: Path) -> None:
    folder = tmp_path / "02-Mod"
    nested = folder / "03-A" / "B.md"
    nested.parent.mkdir(parents=True)
    nested.write_text("x", encoding="utf-8")
    assert ca._adopt_nested_spec(folder, "A/B")
    assert (folder / "03-A-B.md").is_file()
    assert not ca._adopt_nested_spec(folder, "A/B")
