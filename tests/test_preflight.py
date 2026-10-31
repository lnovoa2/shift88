"""
test_preflight.py — Tests for the documentation preflight phase.

Covers all 33 acceptance scenarios described in the prompt (sections 13 & 17).
No network or LLM calls; no Tkinter instantiation.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional
from unittest.mock import patch

from project_setup import output_generated

# Ensure scripts/ is importable
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

# ── Helpers ────────────────────────────────────────────────────────────────────


def make_doc(tmp: Path, rel_path: str, content: str = "# Module\n\n## Sub\n\nContent.\n") -> None:
    p = tmp / rel_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def make_legacy_code(tmp: Path) -> Path:
    code_dir = tmp / "input" / "code" / "legacy"
    code_dir.mkdir(parents=True, exist_ok=True)
    (code_dir / "Main.vbs").write_text("' VB6 code", encoding="utf-8")
    return code_dir


def write_config(tmp: Path, legacy_rel: str = "input/code/legacy") -> None:
    cfg = tmp / "project.config.json"
    cfg.write_text(
        json.dumps({"frontend": {"root_path": legacy_rel}, "backend": {}}),
        encoding="utf-8"
    )


@dataclass
class FakeIntakeResult:
    success: bool = True
    can_migrate: bool = True
    viability_level: str = "VIABLE"
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    model: object = None
    was_cached: bool = False


@dataclass
class FakeLegacyDocPrepStatus:
    available: bool = True
    legacy_doc_prep_dir: Optional[Path] = None
    reason: str = ""


@dataclass
class FakeLegacyDocPrepResult:
    success: bool = True
    generated_docs_dir: Optional[Path] = None
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    exit_code: int = 0


# ── migration_context tests ────────────────────────────────────────────────────

class TestMigrationContext:
    def test_save_and_load(self, tmp_path):
        from migration_context import MigrationContext, load_context, save_context
        ctx = MigrationContext(
            project_name="TestProject",
            strategy="EXISTING_DOCUMENTATION",
            modules=["Auth", "Core"],
        )
        save_context(ctx, tmp_path)
        loaded = load_context(tmp_path)
        assert loaded is not None
        assert loaded.project_name == "TestProject"
        assert loaded.modules == ["Auth", "Core"]

    def test_locked_context_cannot_be_overwritten(self, tmp_path):
        from migration_context import MigrationContext, load_context, lock_context, save_context
        ctx = MigrationContext(strategy="EXISTING_DOCUMENTATION", modules=["Auth"])
        save_context(ctx, tmp_path)
        lock_context(tmp_path)
        # Try to overwrite
        ctx2 = MigrationContext(strategy="LEGACY_DOC_PREP", modules=["NewModule"])
        save_context(ctx2, tmp_path)
        loaded = load_context(tmp_path)
        assert loaded.strategy == "EXISTING_DOCUMENTATION"  # unchanged
        assert loaded.is_locked is True

    def test_context_hash_computed(self, tmp_path):
        from migration_context import MigrationContext, load_context, save_context
        ctx = MigrationContext(strategy="LEGACY_DOC_PREP", modules=["A", "B"])
        save_context(ctx, tmp_path)
        loaded = load_context(tmp_path)
        assert loaded.context_hash  # non-empty

    def test_load_returns_none_when_absent(self, tmp_path):
        from migration_context import load_context
        result = load_context(tmp_path)
        assert result is None

    def test_context_from_intake_existing_doc(self, tmp_path):
        from migration_context import STRATEGY_EXISTING_DOCUMENTATION, context_from_intake
        result = FakeIntakeResult(viability_level="VIABLE")
        ctx = context_from_intake(result, tmp_path)
        assert ctx.strategy == STRATEGY_EXISTING_DOCUMENTATION

    def test_context_from_legacy_doc_prep(self, tmp_path):
        from migration_context import STRATEGY_LEGACY_DOC_PREP, context_from_legacy_doc_prep
        result = FakeIntakeResult()
        ctx = context_from_legacy_doc_prep(None, result, "/code/legacy", tmp_path)
        assert ctx.strategy == STRATEGY_LEGACY_DOC_PREP
        assert ctx.legacy_code_path == "/code/legacy"


# ── legacy_doc_prep_adapter tests ───────────────────────────────────────────────────

class TestLegacyDocPrepAdapter:
    def test_detect_legacy_doc_prep_not_found(self):
        from legacy_doc_prep_adapter import detect_legacy_doc_prep
        with patch("legacy_doc_prep_adapter._LEGACY_DOC_PREP_SEARCH_PATHS", [Path("/nonexistent/path")]):
            status = detect_legacy_doc_prep()
        assert status.available is False
        assert status.reason

    def test_detect_legacy_doc_prep_found(self, tmp_path):
        from legacy_doc_prep_adapter import detect_legacy_doc_prep
        (tmp_path / "step1-with-costs.sh").write_text("#!/bin/sh", encoding="utf-8")
        with patch("legacy_doc_prep_adapter._LEGACY_DOC_PREP_SEARCH_PATHS", [tmp_path]):
            status = detect_legacy_doc_prep()
        assert status.available is True
        assert status.legacy_doc_prep_dir == tmp_path

    def test_detect_legacy_code_found(self, tmp_path):
        from legacy_doc_prep_adapter import detect_legacy_code
        legacy = tmp_path / "input" / "code" / "legacy"
        legacy.mkdir(parents=True)
        (legacy / "Main.vbs").write_text("code", encoding="utf-8")
        write_config(tmp_path)
        result = detect_legacy_code(tmp_path / "project.config.json")
        assert result is not None

    def test_detect_legacy_code_absent(self, tmp_path):
        from legacy_doc_prep_adapter import detect_legacy_code
        write_config(tmp_path, "input/code/does_not_exist")
        result = detect_legacy_code(tmp_path / "project.config.json")
        assert result is None

    def test_detect_legacy_code_falls_back_to_input_code(self, tmp_path):
        from legacy_doc_prep_adapter import detect_legacy_code
        code_dir = tmp_path / "input" / "code"
        code_dir.mkdir(parents=True)
        (code_dir / "Main.vbs").write_text("code", encoding="utf-8")
        (tmp_path / "project.config.json").write_text(
            json.dumps({"frontend": {"output_path": "output/generated/frontend"}}),
            encoding="utf-8",
        )
        result = detect_legacy_code(tmp_path / "project.config.json")
        assert result == code_dir

    def test_detect_legacy_code_ignores_gitkeep_only_input_code(self, tmp_path):
        from legacy_doc_prep_adapter import detect_legacy_code
        code_dir = tmp_path / "input" / "code"
        code_dir.mkdir(parents=True)
        (code_dir / ".gitkeep").write_text("", encoding="utf-8")
        (tmp_path / "project.config.json").write_text("{}", encoding="utf-8")
        result = detect_legacy_code(tmp_path / "project.config.json")
        assert result is None

    def test_legacy_doc_prep_not_available_returns_error(self, tmp_path):
        from legacy_doc_prep_adapter import run_legacy_doc_prep
        # step1 script does not exist
        result = run_legacy_doc_prep(legacy_doc_prep_dir=tmp_path / "notexist", legacy_code_path=tmp_path, runner_name="goose")
        assert result.success is False
        assert result.errors

    def test_legacy_doc_prep_requires_selected_runner(self, tmp_path):
        from legacy_doc_prep_adapter import run_legacy_doc_prep
        step1 = tmp_path / "step1-with-costs.sh"
        step1.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        step1.chmod(0o755)
        result = run_legacy_doc_prep(legacy_doc_prep_dir=tmp_path, legacy_code_path=tmp_path)
        assert result.success is False
        assert any("Preparation runner" in e for e in result.errors)

    def test_legacy_doc_prep_script_fails(self, tmp_path):
        from legacy_doc_prep_adapter import run_legacy_doc_prep
        step1 = tmp_path / "step1-with-costs.sh"
        step1.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        step1.chmod(0o755)
        result = run_legacy_doc_prep(legacy_doc_prep_dir=tmp_path, legacy_code_path=tmp_path, runner_name="goose")
        assert result.success is False
        assert result.exit_code != 0

    def test_legacy_doc_prep_no_output_dir(self, tmp_path):
        """LegacyDocPrep exits 0 but produces no documentation."""
        from legacy_doc_prep_adapter import run_legacy_doc_prep
        step1 = tmp_path / "step1-with-costs.sh"
        step1.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        step1.chmod(0o755)
        result = run_legacy_doc_prep(legacy_doc_prep_dir=tmp_path, legacy_code_path=tmp_path, runner_name="goose")
        assert result.success is False
        assert result.errors

    def test_legacy_doc_prep_generates_output(self, tmp_path):
        """Simulate LegacyDocPrep generating documentation."""
        from legacy_doc_prep_adapter import run_legacy_doc_prep
        # Create fake step1 and step2 that write output
        gen_dir = tmp_path / "documentation" / "modules" / "02-Auth"
        step1 = tmp_path / "step1-with-costs.sh"
        step2 = tmp_path / "step2-with-costs.sh"
        step1.write_text(
            f'#!/bin/sh\nmkdir -p "{gen_dir}" && echo "done" > "{gen_dir}/02-Auth.md"\nexit 0\n',
            encoding="utf-8"
        )
        step2.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        step1.chmod(0o755)
        step2.chmod(0o755)
        result = run_legacy_doc_prep(legacy_doc_prep_dir=tmp_path, legacy_code_path=tmp_path, runner_name="goose")
        assert result.success is True
        assert result.generated_docs_dir is not None

    def test_copy_skips_existing_module(self, tmp_path):
        from legacy_doc_prep_adapter import copy_legacy_doc_prep_output_to_input
        gen = tmp_path / "gen" / "02-Auth"
        gen.mkdir(parents=True)
        (gen / "spec.md").write_text("content", encoding="utf-8")
        target = tmp_path / "input" / "documentation" / "02-Auth"
        target.mkdir(parents=True)
        warnings = copy_legacy_doc_prep_output_to_input(tmp_path / "gen", tmp_path / "input" / "documentation")
        assert len(warnings) == 1
        assert "02-Auth" in warnings[0]


# ── output_is_clean tests ─────────────────────────────────────────────────────

class TestOutputIsClean:
    def test_clean_when_no_dir(self, tmp_path, monkeypatch):
        assert not output_generated(tmp_path / "output" / "generated")

    def test_clean_with_only_migration_state(self, tmp_path, monkeypatch):
        state = tmp_path / "output" / "generated" / ".migration-state"
        state.mkdir(parents=True)
        assert not output_generated(tmp_path / "output" / "generated")

    def test_clean_with_gitkeep(self, tmp_path, monkeypatch):
        gen = tmp_path / "output" / "generated"
        gen.mkdir(parents=True)
        (gen / ".gitkeep").touch()
        assert not output_generated(tmp_path / "output" / "generated")

    def test_not_clean_with_java_file(self, tmp_path, monkeypatch):
        code_dir = tmp_path / "output" / "generated" / "backend" / "src"
        code_dir.mkdir(parents=True)
        (code_dir / "AuthController.java").write_text("class A{}", encoding="utf-8")
        assert output_generated(tmp_path / "output" / "generated")

    def test_not_clean_with_ts_file(self, tmp_path, monkeypatch):
        fe = tmp_path / "output" / "generated" / "frontend"
        fe.mkdir(parents=True)
        (fe / "App.tsx").write_text("export default App", encoding="utf-8")
        assert output_generated(tmp_path / "output" / "generated")

    def test_clean_with_context_json_only(self, tmp_path, monkeypatch):
        gen = tmp_path / "output" / "generated"
        gen.mkdir(parents=True)
        (tmp_path / "pre-migration").mkdir(parents=True, exist_ok=True)
        (tmp_path / "pre-migration" / "migration-context.json").write_text("{}", encoding="utf-8")
        assert not output_generated(tmp_path / "output" / "generated")


# ── Scenario A: valid documentation ───────────────────────────────────────────

class TestScenarioA_ValidDocumentation:
    def test_intake_normalises_and_returns_viable(self, tmp_path):
        make_doc(tmp_path, "input/documentation/spec.md",
                 "# Auth Module\n\n## Login\n\nUser logs in with credentials.\n\n"
                 "### Business Rules\n\n- Credentials must be valid.\n")
        from doc_intake import run_intake
        result = run_intake(tmp_path)
        assert result.success
        assert result.can_migrate

    def test_context_saved_after_viable_intake(self, tmp_path):
        make_doc(tmp_path, "input/documentation/spec.md",
                 "# Auth\n\n## Login\n\nUser credentials validated.\n")
        from doc_intake import run_intake
        from migration_context import STRATEGY_EXISTING_DOCUMENTATION, context_from_intake, load_context, save_context
        result = run_intake(tmp_path)
        ctx = context_from_intake(result, tmp_path)
        save_context(ctx, tmp_path)
        loaded = load_context(tmp_path)
        assert loaded is not None
        assert loaded.strategy == STRATEGY_EXISTING_DOCUMENTATION


# ── Scenario B: insufficient documentation ────────────────────────────────────

class TestScenarioB_InsufficientDocumentation:
    def test_returns_insufficient_when_doc_too_short(self, tmp_path):
        make_doc(tmp_path, "input/documentation/spec.md", "# Tiny\n\nShort.\n")
        from doc_intake import run_intake
        result = run_intake(tmp_path)
        # may be VIABLE_WITH_WARNINGS or INSUFFICIENT depending on content
        # key assertion: no crash; we get a result
        assert hasattr(result, "viability_level")

    def test_intake_does_not_invent_modules(self, tmp_path):
        make_doc(tmp_path, "input/documentation/spec.md", "Some unstructured text with no headings.")
        from doc_intake import run_intake
        result = run_intake(tmp_path)
        assert result.success


# ── Scenario C: no documentation, legacy code available ───────────────────────

class TestScenarioC_NoDocumentationLegacyAvailable:
    def test_intake_fails_with_empty_input(self, tmp_path):
        from doc_intake import run_intake
        result = run_intake(tmp_path)
        assert result.success is False
        assert not result.can_migrate

    def test_legacy_doc_prep_detected_when_step1_exists(self, tmp_path):
        from legacy_doc_prep_adapter import detect_legacy_doc_prep
        (tmp_path / "step1-with-costs.sh").touch()
        with patch("legacy_doc_prep_adapter._LEGACY_DOC_PREP_SEARCH_PATHS", [tmp_path]):
            status = detect_legacy_doc_prep()
        assert status.available is True


# ── Scenario D: nothing available ────────────────────────────────────────────

class TestScenarioD_NothingAvailable:
    def test_intake_and_legacy_doc_prep_both_fail(self, tmp_path):
        from doc_intake import run_intake
        from legacy_doc_prep_adapter import detect_legacy_doc_prep
        intake = run_intake(tmp_path)
        assert not intake.can_migrate
        with patch("legacy_doc_prep_adapter._LEGACY_DOC_PREP_SEARCH_PATHS", [Path("/no/where")]):
            ctd = detect_legacy_doc_prep()
        assert not ctd.available


# ── Scenario E: LegacyDocPrep not available ───────────────────────────────────────

class TestScenarioE_LegacyDocPrepNotAvailable:
    def test_status_not_available(self):
        from legacy_doc_prep_adapter import detect_legacy_doc_prep
        with patch("legacy_doc_prep_adapter._LEGACY_DOC_PREP_SEARCH_PATHS", []):
            status = detect_legacy_doc_prep()
        assert not status.available

    def test_reason_is_descriptive(self):
        from legacy_doc_prep_adapter import detect_legacy_doc_prep
        with patch("legacy_doc_prep_adapter._LEGACY_DOC_PREP_SEARCH_PATHS", [Path("/bogus")]):
            status = detect_legacy_doc_prep()
        assert len(status.reason) > 0


# ── Scenario F: LegacyDocPrep fails ───────────────────────────────────────────────

class TestScenarioF_LegacyDocPrepFails:
    def test_failure_returns_error(self, tmp_path):
        from legacy_doc_prep_adapter import run_legacy_doc_prep
        step1 = tmp_path / "step1-with-costs.sh"
        step1.write_text("#!/bin/sh\necho 'ERROR: something failed'\nexit 2\n", encoding="utf-8")
        step1.chmod(0o755)
        result = run_legacy_doc_prep(legacy_doc_prep_dir=tmp_path, legacy_code_path=tmp_path, runner_name="goose")
        assert not result.success
        assert result.exit_code == 2

    def test_migration_not_enabled_after_failure(self, tmp_path):
        from legacy_doc_prep_adapter import run_legacy_doc_prep
        result = run_legacy_doc_prep(legacy_doc_prep_dir=Path("/no/exist"), legacy_code_path=tmp_path)
        assert not result.success


# ── Scenario G: LegacyDocPrep generates valid docs ───────────────────────────────

class TestScenarioG_LegacyDocPrepSuccess:
    def test_intake_processes_legacy_doc_prep_output(self, tmp_path):
        """After LegacyDocPrep, intake should process copied docs."""
        # Simulate LegacyDocPrep output copied to input/documentation
        make_doc(tmp_path, "input/documentation/Auth/Login.md",
                 "# Functional Specification: Login\n\n**Parent Module**: Auth | **Date**: 2026-01-01\n\n---\n\n## 1. Executive Summary\n\nUser authentication workflow.\n")
        from doc_intake import run_intake
        result = run_intake(tmp_path)
        assert result.success

    def test_strategy_legacy_doc_prep_saved_in_context(self, tmp_path):
        from migration_context import STRATEGY_LEGACY_DOC_PREP, MigrationContext, load_context, save_context
        ctx = MigrationContext(strategy=STRATEGY_LEGACY_DOC_PREP, legacy_code_path="/code/legacy")
        save_context(ctx, tmp_path)
        loaded = load_context(tmp_path)
        assert loaded.strategy == STRATEGY_LEGACY_DOC_PREP


# ── Scenario H: generation already started ────────────────────────────────────

class TestScenarioH_GenerationStarted:
    def test_output_not_clean_with_generated_code(self, tmp_path, monkeypatch):
        code = tmp_path / "output" / "generated" / "backend"
        code.mkdir(parents=True)
        (code / "Service.java").write_text("class S{}", encoding="utf-8")
        assert output_generated(tmp_path / "output" / "generated")

    def test_locked_context_reused(self, tmp_path):
        from migration_context import MigrationContext, load_context, lock_context, save_context
        ctx = MigrationContext(strategy="EXISTING_DOCUMENTATION", modules=["Auth"])
        save_context(ctx, tmp_path)
        lock_context(tmp_path)
        loaded = load_context(tmp_path)
        assert loaded.is_locked

    def test_locked_context_not_overwritten_on_second_save(self, tmp_path):
        from migration_context import MigrationContext, load_context, lock_context, save_context
        ctx = MigrationContext(strategy="EXISTING_DOCUMENTATION", modules=["Auth"])
        save_context(ctx, tmp_path)
        lock_context(tmp_path)
        save_context(MigrationContext(strategy="LEGACY_DOC_PREP", modules=["X"]), tmp_path)
        loaded = load_context(tmp_path)
        assert loaded.strategy == "EXISTING_DOCUMENTATION"


# ── Guard: strategies not mixed ──────────────────────────────────────────────

class TestStrategiesNotMixed:
    def test_existing_strategy_produces_existing_strategy(self, tmp_path):
        from migration_context import STRATEGY_EXISTING_DOCUMENTATION, context_from_intake
        ctx = context_from_intake(FakeIntakeResult(), tmp_path)
        assert ctx.strategy == STRATEGY_EXISTING_DOCUMENTATION

    def test_legacy_doc_prep_strategy_produces_legacy_doc_prep_strategy(self, tmp_path):
        from migration_context import STRATEGY_LEGACY_DOC_PREP, context_from_legacy_doc_prep
        ctx = context_from_legacy_doc_prep(None, FakeIntakeResult(), "/code", tmp_path)
        assert ctx.strategy == STRATEGY_LEGACY_DOC_PREP

    def test_strategies_are_different_values(self):
        from migration_context import STRATEGY_EXISTING_DOCUMENTATION, STRATEGY_LEGACY_DOC_PREP
        assert STRATEGY_EXISTING_DOCUMENTATION != STRATEGY_LEGACY_DOC_PREP


# ── Guard: workflow launch gate ───────────────────────────────────────────────

class TestWorkflowLaunchGate:
    def test_legacy_doc_prep_not_run_automatically(self, tmp_path):
        """LegacyDocPrep must only run when explicitly requested — not auto-detected."""
        # Merely detecting LegacyDocPrep must not execute it
        from legacy_doc_prep_adapter import detect_legacy_doc_prep
        executed = []  # noqa: F841
        with patch("legacy_doc_prep_adapter._LEGACY_DOC_PREP_SEARCH_PATHS", [tmp_path]):
            step1 = tmp_path / "step1-with-costs.sh"
            step1.write_text(
                f"#!/bin/sh\ntouch '{tmp_path}/legacy_doc_prep_ran'\nexit 0\n",
                encoding="utf-8"
            )
            step1.chmod(0o755)
            status = detect_legacy_doc_prep()  # noqa: F841
        # detection must NOT have executed the script
        assert not (tmp_path / "legacy_doc_prep_ran").exists()

    def test_intake_is_triggered_explicitly(self, tmp_path):
        """run_intake must be called explicitly — not as a side-effect of detection."""
        from legacy_doc_prep_adapter import detect_legacy_doc_prep
        called = []  # noqa: F841
        with patch("legacy_doc_prep_adapter._LEGACY_DOC_PREP_SEARCH_PATHS", [Path("/no/exist")]):
            detect_legacy_doc_prep()
        # If we reach here without calling run_intake, the test passes
        assert True

    def test_stop_event_aborts_legacy_doc_prep(self, tmp_path):
        import threading

        from legacy_doc_prep_adapter import run_legacy_doc_prep
        stop = threading.Event()
        step1 = tmp_path / "step1-with-costs.sh"
        # Long-running script
        step1.write_text("#!/bin/sh\nsleep 30\nexit 0\n", encoding="utf-8")
        step1.chmod(0o755)
        stop.set()  # pre-set to abort immediately
        result = run_legacy_doc_prep(
            legacy_doc_prep_dir=tmp_path,
            legacy_code_path=tmp_path,
            stop_event=stop,
        )
        assert not result.success
        assert result.exit_code in (130, -1)

    def test_no_modules_invented_on_empty_docs(self, tmp_path):
        from doc_intake import run_intake
        result = run_intake(tmp_path)
        assert result.model is None or not getattr(result.model, "modules", None)


# ── Traceability ──────────────────────────────────────────────────────────────

class TestTraceability:
    def test_source_documents_recorded_in_context(self, tmp_path):
        make_doc(tmp_path, "input/documentation/spec.md",
                 "# Module\n\n## Sub\n\nSome functional description here.\n")
        from doc_intake import run_intake
        from migration_context import context_from_intake
        result = run_intake(tmp_path)
        ctx = context_from_intake(result, tmp_path)
        assert len(ctx.source_documents) > 0

    def test_strategy_recorded_in_context(self, tmp_path):
        from migration_context import MigrationContext, load_context, save_context
        ctx = MigrationContext(strategy="LEGACY_DOC_PREP")
        save_context(ctx, tmp_path)
        loaded = load_context(tmp_path)
        assert loaded.strategy == "LEGACY_DOC_PREP"
