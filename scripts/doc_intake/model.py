"""
Canonical data model for MigraT AI Documentation Intake.

All dataclasses are JSON-serialisable via dataclasses.asdict().
Schema version is embedded in CanonicalModel so stored artefacts are
self-describing and forward-compatible.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

CANONICAL_MODEL_SCHEMA_VERSION = "1.0"


# ── Enumerations ──────────────────────────────────────────────────────────────

class DocFormat(str, Enum):
    LEGACY_DOC_PREP_STRUCTURED = "legacy_doc_prep_structured"
    MARKDOWN = "markdown"
    PLAIN_TEXT = "plain_text"
    HTML = "html"
    JSON_STRUCTURED = "json_structured"
    YAML_STRUCTURED = "yaml_structured"
    DOCX = "docx"
    PDF = "pdf"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


class SupportLevel(str, Enum):
    FULL = "full"
    PARTIAL = "partial"
    DETECTED_NOT_PROCESSABLE = "detected_not_processable"
    NOT_SUPPORTED = "not_supported"


class ConfidenceLevel(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    UNKNOWN = "unknown"


class ClassificationStatus(str, Enum):
    CLASSIFIED = "classified"
    TRANSVERSAL = "transversal"
    DUPLICATE = "duplicate"
    CONTRADICTORY = "contradictory"
    AMBIGUOUS = "ambiguous"
    NON_FUNCTIONAL = "non_functional"
    UNCLASSIFIED = "unclassified"
    PENDING_REVIEW = "pending_review"


class MigrationStatus(str, Enum):
    MIGRATABLE = "MIGRATABLE"
    MOCK_ONLY = "MOCK_ONLY"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    MIXED = "MIXED"


class ViabilityLevel(str, Enum):
    VIABLE = "VIABLE"
    VIABLE_WITH_WARNINGS = "VIABLE_WITH_WARNINGS"
    INSUFFICIENT = "INSUFFICIENT"
    BLOCKED = "BLOCKED"
    REQUIRES_REVIEW = "REQUIRES_REVIEW"


# ── Evidence & traceability ───────────────────────────────────────────────────

@dataclass
class Evidence:
    source_file: str
    section: str
    fragment: str
    confidence: ConfidenceLevel = ConfidenceLevel.MEDIUM
    classification_status: ClassificationStatus = ClassificationStatus.CLASSIFIED
    is_inferred: bool = False
    notes: str = ""


@dataclass
class Gap:
    id: str
    description: str
    severity: str = "medium"           # critical / high / medium / low
    source_file: str = ""
    affected_element: str = ""
    recommendation: str = ""


@dataclass
class Warning:
    id: str
    description: str
    severity: str = "medium"
    source_file: str = ""
    is_blocking: bool = False


# ── Functional elements ───────────────────────────────────────────────────────

@dataclass
class Actor:
    name: str
    description: str = ""
    evidence: List[Evidence] = field(default_factory=list)


@dataclass
class BusinessRule:
    id: str
    description: str
    evidence: List[Evidence] = field(default_factory=list)
    is_confirmed: bool = True


@dataclass
class Dependency:
    target: str
    dependency_type: str = "functional"    # functional / data / integration / ui
    description: str = ""
    is_external: bool = False


@dataclass
class Integration:
    name: str
    description: str = ""
    integration_type: str = ""
    evidence: List[Evidence] = field(default_factory=list)


# ── Behavior signals (control→effect, endpoint contract, invariant+oracle) ─────
#
# Extracted verbatim from the LegacyDocPrep spec tables (§3 Events and Invoked
# Logic, §4 Interfaces and Entry Points, §9.1 Invariants and Oracles). These are
# the behavioral contract the migration must replicate; the viability gate reads
# them per-submodule so a source-complete-but-behaviorally-unspecified spec is
# caught before migration instead of at closure.

@dataclass
class BehaviorEvent:
    """A control→effect row: a trigger and the logic/effect it invokes."""
    trigger: str
    invoked_logic: str = ""
    effect: str = ""
    source: str = ""


@dataclass
class InterfaceContract:
    """An entry point / endpoint contract row (REST, SOAP, batch, subroutine…)."""
    identifier: str
    interface_type: str = ""
    purpose: str = ""
    source: str = ""


@dataclass
class BehaviorInvariant:
    """An observable property to preserve, with an executable oracle."""
    description: str
    oracle: str = ""            # input → expected output
    rule: str = ""
    source: str = ""


# ── Canonical submodule & module ──────────────────────────────────────────────

@dataclass
class CanonicalSubmodule:
    id: str
    title: str
    codigo: str
    description: str
    migration_status: MigrationStatus = MigrationStatus.MIGRATABLE
    mock_reason: str = ""
    confidence: ConfidenceLevel = ConfidenceLevel.MEDIUM
    classification_status: ClassificationStatus = ClassificationStatus.CLASSIFIED

    # Functional content
    business_rules: List[BusinessRule] = field(default_factory=list)
    actors: List[Actor] = field(default_factory=list)
    integrations: List[Integration] = field(default_factory=list)
    dependencies: List[Dependency] = field(default_factory=list)

    # Behavior signals (control→effect, endpoint contract, invariant+oracle)
    events: List[BehaviorEvent] = field(default_factory=list)
    interfaces: List[InterfaceContract] = field(default_factory=list)
    invariants: List[BehaviorInvariant] = field(default_factory=list)

    # Traceability
    evidence: List[Evidence] = field(default_factory=list)
    gaps: List[Gap] = field(default_factory=list)
    warnings: List[Warning] = field(default_factory=list)

    # Normalisation metadata
    source_files: List[str] = field(default_factory=list)
    normalised_spec_path: str = ""       # relative path to generated 03-*.md


@dataclass
class CanonicalModule:
    id: str
    title: str
    description: str
    confidence: ConfidenceLevel = ConfidenceLevel.MEDIUM
    classification_status: ClassificationStatus = ClassificationStatus.CLASSIFIED

    submodules: List[CanonicalSubmodule] = field(default_factory=list)
    dependencies: List[Dependency] = field(default_factory=list)
    evidence: List[Evidence] = field(default_factory=list)
    gaps: List[Gap] = field(default_factory=list)
    warnings: List[Warning] = field(default_factory=list)
    source_files: List[str] = field(default_factory=list)

    # Engine-facing computed field (set by artifact_gen)
    launcher_dir_name: str = ""          # e.g. "02-MyModule"


# ── Inventory ─────────────────────────────────────────────────────────────────

@dataclass
class DocumentEntry:
    path: str                            # relative to project root
    filename: str
    detected_format: DocFormat
    support_level: SupportLevel
    size_bytes: int
    sha256: str
    is_original: bool = True             # False for previously-normalised artefacts
    is_empty: bool = False
    parse_error: str = ""
    notes: str = ""


@dataclass
class DocumentInventory:
    project_root: str
    input_dir: str
    documents: List[DocumentEntry] = field(default_factory=list)
    unsupported_count: int = 0
    empty_count: int = 0
    error_count: int = 0

    def processable(self) -> List[DocumentEntry]:
        return [
            d for d in self.documents
            if d.support_level in (SupportLevel.FULL, SupportLevel.PARTIAL)
            and not d.is_empty
            and not d.parse_error
        ]


# ── Viability report ──────────────────────────────────────────────────────────

@dataclass
class ViabilityReport:
    level: ViabilityLevel
    summary: str
    module_count: int
    submodule_count: int
    evidence_count: int
    gap_count: int
    warning_count: int
    blocking_warning_count: int
    reasons: List[str] = field(default_factory=list)
    recommendations: List[str] = field(default_factory=list)
    requires_human_review: List[str] = field(default_factory=list)


# ── Canonical model (root) ────────────────────────────────────────────────────

@dataclass
class CanonicalModel:
    schema_version: str
    project_name: str
    source_description: str
    generated_at: str                    # ISO-8601 timestamp
    intake_version: str                  # version of doc_intake that produced this

    modules: List[CanonicalModule] = field(default_factory=list)
    unclassified_elements: List[Dict[str, Any]] = field(default_factory=list)
    global_gaps: List[Gap] = field(default_factory=list)
    global_warnings: List[Warning] = field(default_factory=list)
    transformation_log: List[Dict[str, Any]] = field(default_factory=list)

    # Source provenance
    inventory: Optional[DocumentInventory] = None
    viability: Optional[ViabilityReport] = None

    # Normalisation metadata
    input_hashes: Dict[str, str] = field(default_factory=dict)  # path → sha256
    is_legacy_doc_prep_source: bool = False
