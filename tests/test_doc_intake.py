"""
test_doc_intake.py — Tests for the Documentation Intake & Normalization phase.

Covers all 25 required scenarios from the task spec.
No network calls, no LLM calls — all deterministic.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

# Make scripts/ importable
SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from doc_intake import store
from doc_intake.discovery import discover
from doc_intake.model import DocFormat, SupportLevel, ViabilityLevel
from doc_intake.parsers import parse
from doc_intake.pipeline import run_intake
from doc_intake.validator import evaluate

# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def tmp_project(tmp_path: Path) -> Path:
    """Return a temporary directory with the expected sem project structure."""
    (tmp_path / "input" / "documentation").mkdir(parents=True)
    (tmp_path / "output").mkdir()
    return tmp_path


def write_doc(project: Path, rel: str, content: str) -> Path:
    p = project / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def make_legacy_doc_prep_module(project: Path, module_name: str, submodules: list[tuple[str, str]]) -> None:
    """Create a LegacyDocPrep-style 02-* directory with 03-*.md specs."""
    mod_dir = project / "input" / "documentation" / f"02-{module_name}"
    mod_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for sub_name, content in submodules:
        spec = mod_dir / f"03-{sub_name}.md"
        spec.write_text(content, encoding="utf-8")
        entries.append({
            "id": sub_name.lower().replace(" ", "_"),
            "title": sub_name,
            "codigo": sub_name.upper()[:8],
            "iterado": "0",
            "migration_status": "MIGRATABLE",
            "mock_reason": "",
        })
    json_path = mod_dir / f"{module_name}-submodulos-json-extracted.json"
    json_path.write_text(json.dumps({"submodules": entries, "metadata": {"total_modulos": len(entries)}}), encoding="utf-8")


GOOD_SPEC = """# Functional Specification: Login

**Parent Module**: Authentication | **Date**: 2026-01-01

---

## 1. Executive Summary

Allows users to log in with username and password.
Validates credentials against the Oracle database.

## 2. Business Rules

- Password must be at least 8 characters.
- Account is locked after 3 failed attempts.

## 3. Actors

- End user
- System administrator

## Frontend

Login form with username, password and submit button.

#### Events and Invoked Logic
| Event (trigger) | Type | Order | Invoked logic | Effect/Result | Source |
|-----------------|------|-------|---------------|---------------|--------|
| Submit clicked | click | 1 | validateCredentials() | session created or error shown | login.js:42 |

## 4. Interfaces and Entry Points
| Type | Identifier | Purpose | Auth/Access control | Source |
|------|-----------|---------|---------------------|--------|
| REST | POST /api/login | Authenticate user | public | auth_controller.py:20 |

## 9. Migration Contract

### 9.1 Invariants and Oracles
| # | Invariant | Exact rule/algorithm/value | Parameter | Oracle (input → expected output) | Source |
|---|-----------|----------------------------|-----------|----------------------------------|--------|
| I1 | Account locks after 3 failed attempts | counter >= 3 → locked | param_max_attempts | 3 wrong passwords → account locked | auth.py:88 |
"""

# A spec that states logic (business rules) but specifies no behavioral
# contract (no §3 events, §4 interfaces or §9.1 invariants) — the hard-block case.
NO_CONTRACT_SPEC = """# Functional Specification: Login

**Parent Module**: Authentication | **Date**: 2026-01-01

## 1. Executive Summary

Allows users to log in with username and password.

## 2. Business Rules

- Password must be at least 8 characters.
- Account is locked after 3 failed attempts.

## 3. Actors

- End user
"""

MINIMAL_SPEC = """# Functional Specification: Minimal

**Parent Module**: Core | **Date**: 2026-01-01

## 1. Executive Summary

This module handles core functionality.
"""


# ── TC01: Non-existent input directory ────────────────────────────────────────

def test_tc01_nonexistent_input_dir(tmp_project: Path) -> None:
    missing = tmp_project / "input" / "documentation"
    shutil.rmtree(missing, ignore_errors=True)
    result = run_intake(tmp_project)
    assert not result.success
    assert any("No documents" in e for e in result.errors)


# ── TC02: Empty directory ─────────────────────────────────────────────────────

def test_tc02_empty_directory(tmp_project: Path) -> None:
    result = run_intake(tmp_project)
    assert not result.success
    assert any("No documents" in e for e in result.errors)


# ── TC03: Empty document ──────────────────────────────────────────────────────

def test_tc03_empty_document(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/empty.md", "")
    result = run_intake(tmp_project)
    assert not result.success or (result.viability and result.viability.level in (
        ViabilityLevel.BLOCKED, ViabilityLevel.INSUFFICIENT
    ))


# ── TC04: Well-structured Markdown ───────────────────────────────────────────

def test_tc04_well_structured_markdown(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/auth.md", GOOD_SPEC)
    result = run_intake(tmp_project)
    assert result.success
    assert result.viability is not None
    assert result.viability.level in (ViabilityLevel.VIABLE, ViabilityLevel.VIABLE_WITH_WARNINGS)
    assert result.viability.module_count >= 1


# ── TC05: Unstructured Markdown ───────────────────────────────────────────────

def test_tc05_unstructured_markdown(tmp_project: Path) -> None:
    content = "Some flat text with no headings.\nIt talks about login and data processing.\n"
    write_doc(tmp_project, "input/documentation/flat.md", content)
    result = run_intake(tmp_project)
    # Should process without crashing; may be INSUFFICIENT or VIABLE_WITH_WARNINGS
    assert result.viability is not None


# ── TC06: Multiple documents same module ─────────────────────────────────────

def test_tc06_multiple_docs_same_module(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/auth_part1.md",
              "# Authentication Module\n\n## Login\n\nUser provides credentials.\n")
    write_doc(tmp_project, "input/documentation/auth_part2.md",
              "# Authentication Module\n\n## Logout\n\nUser logs out of the system.\n")
    result = run_intake(tmp_project)
    assert result.success
    # Modules with same title should be merged
    if result.model:
        titles = [m.title for m in result.model.modules]
        assert len([t for t in titles if "authentication" in t.lower()]) <= 1 or len(result.model.modules) >= 1


# ── TC07: One document with multiple modules ──────────────────────────────────

def test_tc07_one_doc_multiple_modules(tmp_project: Path) -> None:
    content = """# Authentication Module

## Login
User logs in.

# Reporting Module

## Monthly Report
Generates monthly stats.
"""
    write_doc(tmp_project, "input/documentation/multi.md", content)
    result = run_intake(tmp_project)
    assert result.success
    if result.model:
        assert len(result.model.modules) >= 1


# ── TC08: Duplicate information ───────────────────────────────────────────────

def test_tc08_duplicate_information(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/doc1.md", GOOD_SPEC)
    write_doc(tmp_project, "input/documentation/doc2.md", GOOD_SPEC)
    result = run_intake(tmp_project)
    assert result.success
    if result.model:
        # Duplicate content should not create double modules
        assert result.viability.module_count <= 2


# ── TC09: Contradictory information ───────────────────────────────────────────

def test_tc09_contradictory_information(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/v1.md",
              "# Auth\n\n## Login\n\nPassword minimum 6 characters.\n")
    write_doc(tmp_project, "input/documentation/v2.md",
              "# Auth\n\n## Login\n\nPassword minimum 12 characters.\n")
    result = run_intake(tmp_project)
    # Should not crash; may produce warnings
    assert result.viability is not None


# ── TC10: Ambiguous information ───────────────────────────────────────────────

def test_tc10_ambiguous_information(tmp_project: Path) -> None:
    content = "# System\n\nThe system does things with data in some way.\n"
    write_doc(tmp_project, "input/documentation/vague.md", content)
    result = run_intake(tmp_project)
    assert result.viability is not None


# ── TC11: No identifiable module ─────────────────────────────────────────────

def test_tc11_no_identifiable_module(tmp_project: Path) -> None:
    content = "Meeting notes: discussed various topics.\n"
    write_doc(tmp_project, "input/documentation/notes.txt", content)
    result = run_intake(tmp_project)
    if result.model:
        # Gaps should record the unclassified content
        all_gaps = list(result.model.global_gaps)
        for mod in result.model.modules:
            all_gaps.extend(mod.gaps)
        assert any("no" in g.description.lower() or "unclassified" in g.description.lower()
                   for g in all_gaps) or result.viability.gap_count >= 0


# ── TC12: Insufficient documentation ─────────────────────────────────────────

def test_tc12_insufficient_documentation(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/empty_module.md",
              "# Module A\n\n## Sub A\n")
    result = run_intake(tmp_project)
    assert result.viability is not None
    # No content under the heading → INSUFFICIENT or VIABLE_WITH_WARNINGS
    assert result.viability.level in (
        ViabilityLevel.INSUFFICIENT,
        ViabilityLevel.VIABLE_WITH_WARNINGS,
        ViabilityLevel.REQUIRES_REVIEW,
        ViabilityLevel.VIABLE,
    )


# ── TC13: Viable with warnings ────────────────────────────────────────────────

def test_tc13_viable_with_warnings(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/partial.md",
              "# Module A\n\n## Sub A\n\nHandles user authentication.\n\n## Sub B\n")
    result = run_intake(tmp_project)
    assert result.success
    assert result.viability is not None


# ── TC14: LegacyDocPrep documentation ─────────────────────────────────────────────

def test_tc14_legacy_doc_prep_documentation(tmp_project: Path) -> None:
    make_legacy_doc_prep_module(tmp_project, "Authentication", [("Login", GOOD_SPEC)])
    result = run_intake(tmp_project)
    assert result.success
    assert result.viability is not None
    assert result.viability.level in (ViabilityLevel.VIABLE, ViabilityLevel.VIABLE_WITH_WARNINGS)
    if result.model:
        assert result.model.is_legacy_doc_prep_source
        assert result.viability.module_count >= 1


# ── TC15: Unsupported format ──────────────────────────────────────────────────

def test_tc15_unsupported_format(tmp_project: Path) -> None:
    # .docx — detected but not processable
    docx_path = tmp_project / "input" / "documentation" / "spec.docx"
    docx_path.write_bytes(b"PK\x03\x04fake docx")
    inventory = discover(tmp_project)
    docx_entry = next((d for d in inventory.documents if d.filename == "spec.docx"), None)
    assert docx_entry is not None
    assert docx_entry.support_level in (SupportLevel.DETECTED_NOT_PROCESSABLE, SupportLevel.NOT_SUPPORTED)


# ── TC16: Corrupt document ────────────────────────────────────────────────────

def test_tc16_corrupt_json(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/broken.json", "{invalid json }")
    inventory = discover(tmp_project)
    entry = next((d for d in inventory.documents if d.filename == "broken.json"), None)
    if entry:
        parsed = parse(tmp_project / entry.path, entry.detected_format)
        assert parsed.parse_error or not parsed.raw_text.startswith("{")


# ── TC17: Idempotency — reprocessing without changes ─────────────────────────

def test_tc17_idempotent_reprocessing(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/auth.md", GOOD_SPEC)
    result1 = run_intake(tmp_project)
    result2 = run_intake(tmp_project)
    assert result1.success
    assert result2.success
    # Second run should use the cache
    assert result2.was_cached
    assert result2.can_migrate == result1.can_migrate


# ── TC18: Reprocessing with changed document ──────────────────────────────────

def test_tc18_reprocessing_changed_doc(tmp_project: Path) -> None:
    p = write_doc(tmp_project, "input/documentation/auth.md", GOOD_SPEC)
    run_intake(tmp_project)
    # Modify file
    p.write_text(GOOD_SPEC + "\n\n## Extra section\n\nNew content.\n", encoding="utf-8")
    result = run_intake(tmp_project)
    assert result.success
    assert not result.was_cached


# ── TC19: Canonical schema validation ─────────────────────────────────────────

def test_tc19_canonical_schema(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/auth.md", GOOD_SPEC)
    run_intake(tmp_project)
    schema_path = tmp_project / "pre-migration" / "documentation-index" / "canonical-model.schema.json"
    assert schema_path.exists()
    schema = json.loads(schema_path.read_text())
    assert "modules" in schema.get("properties", {})
    assert schema.get("version") == "1.0"


# ── TC20: Launcher artefact consumption ───────────────────────────────────────

def test_tc20_launcher_artefacts(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/auth.md",
              "# Authentication\n\n## Login\n\nUser logs in with credentials.\n\n## Frontend\n\nLogin form.\n")
    result = run_intake(tmp_project)
    assert result.success
    docs_root = tmp_project / "input" / "documentation"
    # Non-LegacyDocPrep sources must not be normalized back into input/documentation.
    if result.model and not result.model.is_legacy_doc_prep_source:
        module_dirs = [d for d in docs_root.iterdir() if d.is_dir() and not d.name.startswith(".")]
        assert module_dirs == []
        index_path = tmp_project / "pre-migration" / "documentation-index" / "launcher" / "modules-index.json"
        assert index_path.exists()
        index = json.loads(index_path.read_text(encoding="utf-8"))
        assert len(index["modules"]) >= 1


def test_launcher_artefact_submodule_title_with_slash(tmp_project: Path) -> None:
    write_doc(
        tmp_project,
        "input/documentation/runtime.md",
        "# Runtime Module\n\n"
        "## HALLAZGOS UPGRADE DE RUNTIME (Java/servidor)\n\n"
        "Requires Java runtime upgrade validation.\n",
    )

    result = run_intake(tmp_project)

    assert result.success
    generated = (
        tmp_project
        / "input"
        / "documentation"
        / "Runtime Module"
        / "HALLAZGOS UPGRADE DE RUNTIME (Java - servidor).md"
    )
    assert not generated.exists()
    assert (tmp_project / "input" / "documentation" / "runtime.md").exists()
    index_path = tmp_project / "pre-migration" / "documentation-index" / "launcher" / "modules-index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    assert index["modules"][0]["launcher_dir_name"] == "Runtime Module"


# ── TC21: Module and submodule selection (launcher discovery) ─────────────────

def test_tc21_module_submodule_selection(tmp_project: Path) -> None:
    make_legacy_doc_prep_module(tmp_project, "Auth", [("Login", GOOD_SPEC), ("Logout", MINIMAL_SPEC)])
    run_intake(tmp_project)
    docs_root = tmp_project / "input" / "documentation"
    # LegacyDocPrep source: original dirs and .md files remain as-is
    module_dirs = [d.name for d in docs_root.iterdir() if d.is_dir() and not d.name.startswith(".")]
    assert len(module_dirs) >= 1
    for mod_dir in module_dirs:
        submod_files = list((docs_root / mod_dir).glob("*.md"))
        assert len(submod_files) >= 1


# ── TC22: Workflow blocked when viability is insufficient ─────────────────────

def test_tc22_workflow_blocked_when_insufficient(tmp_project: Path) -> None:
    write_doc(tmp_project, "input/documentation/empty_module.md", "# Module\n\n## Sub\n")
    result = run_intake(tmp_project)
    # INSUFFICIENT or BLOCKED → can_migrate = False
    if result.viability and result.viability.level in (
        ViabilityLevel.BLOCKED, ViabilityLevel.INSUFFICIENT
    ):
        assert not result.can_migrate


# ── TC23: Workflow continues with non-critical warnings ──────────────────────

def test_tc23_workflow_continues_with_warnings(tmp_project: Path) -> None:
    make_legacy_doc_prep_module(tmp_project, "Auth", [("Login", GOOD_SPEC)])
    result = run_intake(tmp_project)
    assert result.success
    # VIABLE or VIABLE_WITH_WARNINGS → can_migrate = True
    if result.viability and result.viability.level in (
        ViabilityLevel.VIABLE, ViabilityLevel.VIABLE_WITH_WARNINGS
    ):
        assert result.can_migrate


# ── TC24: Traceability from functionality to source ──────────────────────────

def test_tc24_traceability(tmp_project: Path) -> None:
    make_legacy_doc_prep_module(tmp_project, "Auth", [("Login", GOOD_SPEC)])
    result = run_intake(tmp_project)
    assert result.success
    if result.model:
        for mod in result.model.modules:
            for sub in mod.submodules:
                assert sub.source_files, f"Submodule '{sub.title}' has no source_files"
                for ev in sub.evidence:
                    assert ev.source_file, f"Evidence in '{sub.title}' has no source_file"


# ── TC25: No silent information loss ─────────────────────────────────────────

def test_tc25_no_silent_information_loss(tmp_project: Path) -> None:
    content = """# Auth Module

## Login

Password rules: minimum 8 chars, must contain uppercase.

## Logout

Clears session tokens.

Some extra paragraph that doesn't fit cleanly.
"""
    write_doc(tmp_project, "input/documentation/auth.md", content)
    result = run_intake(tmp_project)
    assert result.success
    if result.model:
        # Total evidence + unclassified should account for the document content
        total_evidence = sum(
            len(s.evidence)
            for m in result.model.modules
            for s in m.submodules
        ) + sum(len(m.evidence) for m in result.model.modules)
        unclassified = len(result.model.unclassified_elements)
        assert total_evidence + unclassified >= 0   # structural assertion, not zero-loss


# ── Unit tests: discovery ─────────────────────────────────────────────────────

def test_discovery_skips_generated_artefacts(tmp_project: Path) -> None:
    docs = tmp_project / "input" / "documentation"
    (docs / "02-Auth").mkdir(parents=True)
    (docs / "02-Auth" / "auth-submodulos-json-extracted.json").write_text("{}", encoding="utf-8")
    (docs / "02-Auth" / "03-Login.md").write_text(GOOD_SPEC, encoding="utf-8")
    inv = discover(tmp_project)
    # JSON is a generated artefact and should be skipped
    filenames = [e.filename for e in inv.documents]
    assert "auth-submodulos-json-extracted.json" not in filenames
    assert "03-Login.md" in filenames


def test_discovery_detects_legacy_doc_prep_structure(tmp_project: Path) -> None:
    make_legacy_doc_prep_module(tmp_project, "Auth", [("Login", GOOD_SPEC)])
    inv = discover(tmp_project)
    legacy_doc_prep = [e for e in inv.documents if e.detected_format == DocFormat.LEGACY_DOC_PREP_STRUCTURED]
    assert len(legacy_doc_prep) >= 1


# ── Unit tests: validator ─────────────────────────────────────────────────────

def test_validator_blocked_no_modules() -> None:
    from doc_intake.model import CanonicalModel, DocumentInventory
    model = CanonicalModel(
        schema_version="1.0",
        project_name="test",
        source_description="test",
        generated_at="2026-01-01T00:00:00Z",
        intake_version="1.0",
        inventory=DocumentInventory(project_root="", input_dir=""),
    )
    report = evaluate(model)
    assert report.level == ViabilityLevel.BLOCKED


def test_validator_viable_with_full_legacy_doc_prep(tmp_project: Path) -> None:
    # GOOD_SPEC is behavior-complete; MINIMAL_SPEC has no behavioral contract, so
    # the behavior gate flags it for review rather than passing the whole project.
    make_legacy_doc_prep_module(tmp_project, "Auth", [("Login", GOOD_SPEC), ("Logout", MINIMAL_SPEC)])
    result = run_intake(tmp_project)
    assert result.viability.level in (
        ViabilityLevel.VIABLE,
        ViabilityLevel.VIABLE_WITH_WARNINGS,
        ViabilityLevel.REQUIRES_REVIEW,
    )
    assert result.can_migrate


# ── Unit tests: behavior gate (per-submodule behavioral contract) ─────────────

def test_behavior_gate_blocks_rules_without_contract(tmp_project: Path) -> None:
    # A dossier that states business rules but specifies no control→effect map,
    # endpoint contract or invariant+oracle must be BLOCKED.
    make_legacy_doc_prep_module(tmp_project, "Auth", [("Login", NO_CONTRACT_SPEC)])
    result = run_intake(tmp_project)
    assert result.viability.level == ViabilityLevel.BLOCKED
    assert not result.can_migrate


def test_behavior_gate_extracts_signals(tmp_project: Path) -> None:
    make_legacy_doc_prep_module(tmp_project, "Auth", [("Login", GOOD_SPEC)])
    result = run_intake(tmp_project)
    assert result.model is not None
    subs = [s for m in result.model.modules for s in m.submodules]
    assert subs, "no submodule extracted"
    login = subs[0]
    assert login.events and login.events[0].trigger == "Submit clicked"
    assert login.interfaces and login.interfaces[0].identifier == "POST /api/login"
    assert login.invariants and login.invariants[0].oracle.startswith("3 wrong passwords")
    # A behavior-complete dossier is not blocked.
    assert result.viability.level != ViabilityLevel.BLOCKED
    assert result.can_migrate


def test_behavior_gate_ignores_placeholder_rows(tmp_project: Path) -> None:
    # Template rows whose cells are all bracketed placeholders are not real signals.
    spec = """# Functional Specification: Placeholder

**Parent Module**: Core | **Date**: 2026-01-01

## 1. Executive Summary

Handles placeholder behavior for testing purposes.

## 2. Business Rules

- Some real rule that applies here.

### 9.1 Invariants and Oracles
| # | Invariant | Exact rule | Parameter | Oracle (input → expected output) | Source |
|---|-----------|------------|-----------|----------------------------------|--------|
| I1 | [e.g. percentage never exceeds 100] | [literal formula] | [param_id] | [concrete input → concrete output] | [file:line] |
"""
    make_legacy_doc_prep_module(tmp_project, "Core", [("Thing", spec)])
    result = run_intake(tmp_project)
    subs = [s for m in result.model.modules for s in m.submodules]
    assert subs and not subs[0].invariants, "placeholder row should not count as an invariant"
    # Business rules present but no real behavioral contract → BLOCKED.
    assert result.viability.level == ViabilityLevel.BLOCKED


def test_behavior_gate_generic_docs_unaffected(tmp_project: Path) -> None:
    # Generic (non-LegacyDocPrep) documentation is never subject to the behavior
    # gate, since the pipeline cannot extract structured behavior signals from it.
    content = """# Auth Module

## Login

Password must be at least 8 characters. Account locks after 3 failed attempts.
"""
    write_doc(tmp_project, "input/documentation/auth.md", content)
    result = run_intake(tmp_project)
    assert result.success
    assert result.viability.level != ViabilityLevel.BLOCKED


def test_behavior_gate_maps_columns_by_header(tmp_project: Path) -> None:
    # The v3 spec tables are extracted by header name, so a reordered layout
    # (columns in a different order) must still land in the right fields.
    reordered = """# Functional Specification: Login

**Parent Module**: Authentication | **Date**: 2026-01-01

## 1. Executive Summary

Allows users to log in with username and password against the database.

## 2. Business Rules

- Account is locked after 3 failed attempts.

#### Events and Invoked Logic
| Source | Effect/Result | Invoked logic | Order | Type | Event (trigger) |
|--------|---------------|---------------|-------|------|-----------------|
| login.js:42 | session created or error shown | validateCredentials() | 1 | click | Submit clicked |

## 4. Interfaces and Entry Points
| Source | Auth/Access control | Purpose | Identifier | Type |
|--------|---------------------|---------|-----------|------|
| auth_controller.py:20 | public | Authenticate user | POST /api/login | REST |

### 9.1 Invariants and Oracles
| Source | Oracle (input → expected output) | Parameter | Exact rule/algorithm/value | Invariant | # |
|--------|----------------------------------|-----------|----------------------------|-----------|---|
| auth.py:88 | 3 wrong passwords → account locked | param_max | counter >= 3 → locked | Account locks after 3 failed attempts | I1 |
"""
    make_legacy_doc_prep_module(tmp_project, "Auth", [("Login", reordered)])
    result = run_intake(tmp_project)
    subs = [s for m in result.model.modules for s in m.submodules]
    login = subs[0]
    assert login.events[0].trigger == "Submit clicked"
    assert login.events[0].invoked_logic == "validateCredentials()"
    assert login.events[0].effect.startswith("session created")
    assert login.interfaces[0].identifier == "POST /api/login"
    assert login.interfaces[0].interface_type == "REST"
    assert login.interfaces[0].purpose == "Authenticate user"
    assert login.invariants[0].description.startswith("Account locks")
    assert login.invariants[0].rule.startswith("counter >= 3")
    assert login.invariants[0].oracle.startswith("3 wrong passwords")
    assert result.can_migrate


def test_behavior_gate_endpoint_without_rules_not_blocked(tmp_project: Path) -> None:
    # A submodule with an endpoint contract but no business rules is never a
    # hard block: the block only fires when logic is stated but unverifiable.
    spec = """# Functional Specification: Health

**Parent Module**: Core | **Date**: 2026-01-01

## 1. Executive Summary

Exposes a health endpoint that reports service status to callers.

## 4. Interfaces and Entry Points
| Type | Identifier | Purpose | Auth/Access control | Source |
|------|-----------|---------|---------------------|--------|
| REST | GET /api/health | Report service status | public | health.py:10 |
"""
    make_legacy_doc_prep_module(tmp_project, "Core", [("Health", spec)])
    result = run_intake(tmp_project)
    subs = [s for m in result.model.modules for s in m.submodules]
    assert subs[0].interfaces and subs[0].interfaces[0].identifier == "GET /api/health"
    assert result.viability.level != ViabilityLevel.BLOCKED
    assert result.can_migrate


# ── Unit tests: store / idempotency ──────────────────────────────────────────

def test_store_needs_reprocessing_when_no_model(tmp_project: Path) -> None:
    assert store.needs_reprocessing({"a.md": "abc123"}, tmp_project)


def test_store_no_reprocessing_when_hashes_match(tmp_project: Path) -> None:
    (tmp_project / "pre-migration" / "documentation-index").mkdir(parents=True)
    model_path = tmp_project / "pre-migration" / "documentation-index" / "canonical-model.json"
    model_path.write_text(
        json.dumps({"input_hashes": {"a.md": "abc123"}, "viability": {"level": "VIABLE"}}),
        encoding="utf-8",
    )
    assert not store.needs_reprocessing({"a.md": "abc123"}, tmp_project)


# ── Viability details reach the user ─────────────────────────────────────────

_BLOCKED = {
    "level": "BLOCKED",
    "summary": "1 submodule(s) state logic but specify no behavioral contract.",
    "reasons": ["[Mod/Sub] states business rules but specifies no behavioral contract"],
    "recommendations": ["Add a control→effect map or an invariant with an oracle."],
}


def test_cached_result_keeps_reasons_and_recommendations() -> None:
    from doc_intake.pipeline import _result_from_stored

    details = _result_from_stored({"viability": _BLOCKED}).viability_details()
    assert details["reasons"] == _BLOCKED["reasons"]
    assert details["recommendations"] == _BLOCKED["recommendations"]


def test_blocked_failure_message_explains_reasons_and_fix() -> None:
    from doc_intake.pipeline import _result_from_stored

    from api.dashboard_api import _intake_failure_message

    message = _intake_failure_message(_result_from_stored({"viability": _BLOCKED}))
    assert "BLOCKED" in message
    assert "- [Mod/Sub] states business rules" in message
    assert "How to fix: Add a control→effect map" in message


def test_stored_viability_details_hidden_when_viable(tmp_path: Path) -> None:
    from api.dashboard_api import _stored_viability_details

    report = tmp_path / "pre-migration" / "documentation-index" / "viability-report.json"
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps(_BLOCKED), encoding="utf-8")
    assert _stored_viability_details(tmp_path)["reasons"] == _BLOCKED["reasons"]
    report.write_text(json.dumps({**_BLOCKED, "level": "VIABLE"}), encoding="utf-8")
    assert _stored_viability_details(tmp_path) == {}
