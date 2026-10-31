"""
validator.py — Viability evaluation of a CanonicalModel.

Produces a ViabilityReport based on:
  - Module/submodule counts
  - Evidence density
  - Gap severity
  - Blocking warnings
  - Description completeness

Rules:
  BLOCKED          → no modules, or no submodules at all, or critical-severity
                     gaps without any functional description
  INSUFFICIENT     → modules exist but no submodule has a usable description
  REQUIRES_REVIEW  → significant unclassified content or contradictions
  VIABLE_WITH_WARNINGS → module/submodule structure present but gaps or warnings
  VIABLE           → everything looks good
"""
from __future__ import annotations

from typing import List

from .model import (
    CanonicalModel,
    Gap,
    ViabilityLevel,
    ViabilityReport,
    Warning,
)

_MIN_DESCRIPTION_LENGTH = 20   # chars for a description to be "useful"

# Descriptions that LegacyDocPrep writes when a section has no content.
# These must not be treated as real business rules.
_PLACEHOLDER_DESCRIPTIONS: frozenset[str] = frozenset({
    "no aplica", "no aplica.", "n/a", "none", "not applicable",
    "not applicable.", "sin datos", "–", "-", "",
})


def _count_critical_gaps(gaps: List[Gap]) -> int:
    return sum(1 for g in gaps if g.severity in ("critical", "high"))


def _count_blocking_warnings(warnings: List[Warning]) -> int:
    return sum(1 for w in warnings if w.is_blocking)


def _real_business_rules(sub) -> list:
    """Return business rules whose description is not a LegacyDocPrep placeholder.

    The agent writes "No aplica." (and variants) when a spec section is empty.
    Counting those as real rules causes false-positive BLOCKED verdicts.
    """
    rules = getattr(sub, "business_rules", None) or []
    return [
        r for r in rules
        if (
            (r.get("description", "") if isinstance(r, dict) else getattr(r, "description", ""))
            or ""
        ).strip().lower() not in _PLACEHOLDER_DESCRIPTIONS
    ]


def _submodule_has_content(sub) -> bool:
    """True if a submodule has at least a description or a business rule."""
    return bool(
        (sub.description and len(sub.description.strip()) >= _MIN_DESCRIPTION_LENGTH)
        or sub.business_rules
        or sub.evidence
    )


def _has_behavior_signal(sub) -> bool:
    """True if the submodule carries any behavioral contract: a control→effect
    map (events), an endpoint/entry-point contract (interfaces), or an
    invariant+oracle."""
    return bool(getattr(sub, "events", None)
                or getattr(sub, "interfaces", None)
                or getattr(sub, "invariants", None))


_NON_BEHAVIORAL_MODULE_KEYWORDS = frozenset({
    "adr", "architecture decision", "architectural decision",
    "decisiones", "decision record", "design decision",
    "design record", "madr",
})


def _is_non_behavioral_module(mod) -> bool:
    """True when the module is an architectural-decision or ADR container.

    ADRs document rationale and constraints, not executable behavior. Requiring
    a control→effect map or invariant+oracle from them is a false positive.
    """
    title = (getattr(mod, "title", "") or "").lower()
    return any(kw in title for kw in _NON_BEHAVIORAL_MODULE_KEYWORDS)


def _behavior_findings(model: CanonicalModel):
    """Per-submodule behavioral-completeness check.

    The migration replicates *behavior*, not just source. A substantive
    submodule that states logic (business rules) but specifies no behavioral
    contract at all is the seed of a source-complete-but-runtime-divergent
    result, so it is a confident hard block. Softer gaps (has some signal but no
    executable oracle, or a bare description with no logic) only warrant review —
    statically deciding a submodule's archetype across arbitrary stacks is not
    reliable, so the gate is fail-safe and never blocks on an ambiguous case.

    Exception: modules identified as ADR/architectural-decision containers are
    documentation artifacts by nature and cannot have executable contracts.
    Their submodules are downgraded from BLOCKED to review.

    Returns (blocked, review): each a list of ``(label, reason)`` tuples.

    Only applies to LegacyDocPrep-sourced models: behavior signals are extracted
    from the dossier spec tables (§3/§4/§9.1), so demanding them from generic
    documentation the pipeline cannot structure that way would be a false
    positive. Generic-doc projects are left untouched.
    """
    blocked = []
    review = []
    if not getattr(model, "is_legacy_doc_prep_source", False):
        return blocked, review
    for mod in model.modules:
        non_behavioral = _is_non_behavioral_module(mod)
        for sub in mod.submodules:
            if not _submodule_has_content(sub):
                continue
            label = f"{mod.title}/{sub.title}"
            has_signal = _has_behavior_signal(sub)
            real_rules = _real_business_rules(sub)
            if real_rules and not has_signal:
                if non_behavioral:
                    review.append((
                        label,
                        "ADR/decision-record module — behavioral contract not applicable; "
                        "migrated as documentation artifact.",
                    ))
                else:
                    blocked.append((
                        label,
                        "states business rules but specifies no behavioral contract "
                        "(no control→effect map, endpoint contract or invariant+oracle); "
                        "behavior cannot be verified after migration.",
                    ))
            elif has_signal and not sub.invariants:
                review.append((
                    label,
                    "has behavior signals but no invariant+oracle; closure has no "
                    "executable contract to verify against.",
                ))
            elif not has_signal:
                review.append((
                    label,
                    "has a description but no behavior signals (control→effect, "
                    "endpoint contract or invariant+oracle); behavioral fidelity is "
                    "under-specified.",
                ))
    return blocked, review


def evaluate(model: CanonicalModel) -> ViabilityReport:
    reasons: List[str] = []
    recommendations: List[str] = []
    requires_review: List[str] = []

    total_modules = len(model.modules)
    total_submodules = sum(len(m.submodules) for m in model.modules)
    total_evidence = sum(
        len(s.evidence)
        for m in model.modules
        for s in m.submodules
    ) + sum(len(m.evidence) for m in model.modules)

    # Collect all gaps and warnings
    all_gaps = list(model.global_gaps)
    all_warnings = list(model.global_warnings)
    for mod in model.modules:
        all_gaps.extend(mod.gaps)
        all_warnings.extend(mod.warnings)
        for sub in mod.submodules:
            all_gaps.extend(sub.gaps)
            all_warnings.extend(sub.warnings)

    critical_gap_count = _count_critical_gaps(all_gaps)
    blocking_warning_count = _count_blocking_warnings(all_warnings)

    submodules_with_content = sum(
        1
        for m in model.modules
        for s in m.submodules
        if _submodule_has_content(s)
    )

    # ── BLOCKED ───────────────────────────────────────────────────────────────
    if total_modules == 0:
        reasons.append("No modules could be identified in the provided documentation.")
        recommendations.append(
            "Ensure documentation contains section headings that describe functional modules."
        )
        return ViabilityReport(
            level=ViabilityLevel.BLOCKED,
            summary="No functional modules identified. Cannot proceed with migration.",
            module_count=0,
            submodule_count=0,
            evidence_count=0,
            gap_count=len(all_gaps),
            warning_count=len(all_warnings),
            blocking_warning_count=blocking_warning_count,
            reasons=reasons,
            recommendations=recommendations,
        )

    if total_submodules == 0:
        reasons.append("Modules were identified but no submodules or functional units were found.")
        recommendations.append(
            "Add submodule-level descriptions within each module, or use 03-*.md files."
        )
        return ViabilityReport(
            level=ViabilityLevel.BLOCKED,
            summary="Modules found but no migratable submodules. Cannot proceed.",
            module_count=total_modules,
            submodule_count=0,
            evidence_count=total_evidence,
            gap_count=len(all_gaps),
            warning_count=len(all_warnings),
            blocking_warning_count=blocking_warning_count,
            reasons=reasons,
            recommendations=recommendations,
        )

    if blocking_warning_count > 0:
        reasons.append(f"{blocking_warning_count} blocking warning(s) prevent migration start.")
        return ViabilityReport(
            level=ViabilityLevel.BLOCKED,
            summary=f"Blocked by {blocking_warning_count} critical issue(s).",
            module_count=total_modules,
            submodule_count=total_submodules,
            evidence_count=total_evidence,
            gap_count=len(all_gaps),
            warning_count=len(all_warnings),
            blocking_warning_count=blocking_warning_count,
            reasons=reasons,
        )

    # ── INSUFFICIENT ─────────────────────────────────────────────────────────
    if submodules_with_content == 0:
        reasons.append(
            "All submodules lack functional descriptions, business rules, or evidence. "
            "Agents cannot produce meaningful output."
        )
        recommendations.append(
            "Each submodule should describe its purpose, inputs, outputs, and at least one business rule."
        )
        return ViabilityReport(
            level=ViabilityLevel.INSUFFICIENT,
            summary="Submodule structure exists but content is empty. Documentation is insufficient.",
            module_count=total_modules,
            submodule_count=total_submodules,
            evidence_count=0,
            gap_count=len(all_gaps),
            warning_count=len(all_warnings),
            blocking_warning_count=0,
            reasons=reasons,
            recommendations=recommendations,
        )

    # ── BLOCKED: behavioral contract missing ───────────────────────────────────
    behavior_blocked, behavior_review = _behavior_findings(model)
    if behavior_blocked:
        for label, why in behavior_blocked:
            reasons.append(f"[{label}] {why}")
        recommendations.append(
            "Complete the migration contract for the listed submodule(s): add a "
            "control→effect map, endpoint/entry-point contract, or at least one "
            "invariant with an executable oracle (input → expected output)."
        )
        return ViabilityReport(
            level=ViabilityLevel.BLOCKED,
            summary=(
                f"{len(behavior_blocked)} submodule(s) state logic but specify no "
                "behavioral contract. Cannot verify migration fidelity."
            ),
            module_count=total_modules,
            submodule_count=total_submodules,
            evidence_count=total_evidence,
            gap_count=len(all_gaps),
            warning_count=len(all_warnings),
            blocking_warning_count=blocking_warning_count,
            reasons=reasons,
            recommendations=recommendations,
        )

    # ── REQUIRES_REVIEW ───────────────────────────────────────────────────────
    if behavior_review:
        for label, why in behavior_review:
            reasons.append(f"[{label}] {why}")
        requires_review.append(
            f"{len(behavior_review)} submodule(s) have under-specified behavior."
        )

    if model.unclassified_elements:
        pct_unclassified = len(model.unclassified_elements) / max(total_evidence + len(model.unclassified_elements), 1)
        if pct_unclassified > 0.40:
            reasons.append(
                f"{len(model.unclassified_elements)} unclassified content fragments "
                f"({pct_unclassified:.0%} of total). Manual review recommended."
            )
            requires_review.append("High proportion of unclassified content.")

    if critical_gap_count >= 3:
        reasons.append(f"{critical_gap_count} critical/high-severity gaps detected.")
        requires_review.append("Multiple critical gaps — validate before migrating.")

    if requires_review:
        return ViabilityReport(
            level=ViabilityLevel.REQUIRES_REVIEW,
            summary="Documentation is usable but has significant issues requiring human review.",
            module_count=total_modules,
            submodule_count=total_submodules,
            evidence_count=total_evidence,
            gap_count=len(all_gaps),
            warning_count=len(all_warnings),
            blocking_warning_count=0,
            reasons=reasons,
            recommendations=recommendations,
            requires_human_review=requires_review,
        )

    # ── VIABLE_WITH_WARNINGS ─────────────────────────────────────────────────
    has_warnings = bool(all_warnings) or bool(all_gaps)
    content_ratio = submodules_with_content / total_submodules if total_submodules else 0

    if has_warnings or content_ratio < 0.80:
        if content_ratio < 0.80:
            reasons.append(
                f"Only {submodules_with_content}/{total_submodules} submodules have usable content."
            )
        if all_gaps:
            reasons.append(f"{len(all_gaps)} gap(s) detected across documentation.")
        return ViabilityReport(
            level=ViabilityLevel.VIABLE_WITH_WARNINGS,
            summary="Documentation is viable for migration but has gaps or warnings. Review before starting.",
            module_count=total_modules,
            submodule_count=total_submodules,
            evidence_count=total_evidence,
            gap_count=len(all_gaps),
            warning_count=len(all_warnings),
            blocking_warning_count=0,
            reasons=reasons,
            recommendations=recommendations,
        )

    # ── VIABLE ────────────────────────────────────────────────────────────────
    return ViabilityReport(
        level=ViabilityLevel.VIABLE,
        summary=(
            f"Documentation is viable. "
            f"{total_modules} module(s), {total_submodules} submodule(s), "
            f"{total_evidence} evidence items."
        ),
        module_count=total_modules,
        submodule_count=total_submodules,
        evidence_count=total_evidence,
        gap_count=len(all_gaps),
        warning_count=len(all_warnings),
        blocking_warning_count=0,
        reasons=reasons,
    )
