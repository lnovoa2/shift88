"""
stack_coherence.py — Stack-agnostic coherence gate between input documentation
and input legacy code.

Problem this solves
-------------------
A migration only makes sense when the functional documentation and the legacy
code describe the *same system*. When the documented technology family and the
code's technology family are fundamentally incompatible, continuing produces code
that compiles but solves the wrong problem. The selected target stack may differ;
that is a migration concern, not an input-coherence bypass. This module detects
input incoherence and lets the caller BLOCK.

Design principles
-----------------
* **Agnostic:** no technology is hardcoded in control flow. Everything the
  detector knows lives in the declarative ``STACK_SIGNALS`` table, so adding a
  new family (Rust, Go, PHP, …) is a data edit, not a code change.
* **Evidence-based:** every verdict carries the concrete signals that produced
  it, so the rendered blocker report names whatever was actually found rather
  than a canned example.
* **Fail-safe:** the detector only returns ``BLOCKED`` when *both* sides are
  confidently identified and belong to incompatible groups. Anything weaker is
  ``REVIEW`` (surface a warning, do not hard-stop) or ``UNKNOWN``.

Public API
----------
``evaluate_coherence(project_root) -> CoherenceReport``
``render_blocker_report(report) -> str``
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ── Verdicts ────────────────────────────────────────────────────────────────

VERDICT_COHERENT = "COHERENT"      # docs and code agree, or safely compatible
VERDICT_REVIEW = "REVIEW"          # weak/ambiguous signal — warn, do not block
VERDICT_BLOCKED = "BLOCKED"        # confident, incompatible → escalate to human
VERDICT_UNKNOWN = "UNKNOWN"        # not enough evidence on one/both sides

# ── Declarative signal table (the ONLY place technologies are named) ─────────
#
# Each entry describes one technology family:
#   family        stable id used in reports
#   group         compatibility group; different groups are incompatible
#   manifest      build/dependency filenames that strongly imply the family
#   extensions    dominant source-file extensions
#   doc_keywords  lowercase substrings that imply the family in prose docs
#
# Weights: a manifest hit is worth more than an extension hit, which is worth
# more than a documentation keyword. Extend this list to teach the detector a
# new stack — no other code changes are required.

@dataclass(frozen=True)
class StackSignals:
    family: str
    group: str
    manifest: Tuple[str, ...] = ()
    extensions: Tuple[str, ...] = ()
    doc_keywords: Tuple[str, ...] = ()


STACK_SIGNALS: Tuple[StackSignals, ...] = (
    StackSignals(
        family="java", group="jvm",
        manifest=("pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle"),
        extensions=(".java",),
        doc_keywords=("maven", "gradle", "spring boot", "spring-boot", "springboot",
                      "jvm", "jakarta", "javax", "@springbootapplication"),
    ),
    StackSignals(
        family="kotlin", group="jvm",
        manifest=("build.gradle.kts",),
        extensions=(".kt", ".kts"),
        doc_keywords=("kotlin",),
    ),
    StackSignals(
        family="python", group="python",
        manifest=("requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile"),
        extensions=(".py",),
        doc_keywords=("pyinstaller", "requirements.txt", "sys.path", "run.py",
                      "__init__.py", "pip install", "virtualenv", "customtkinter",
                      "mediapipe", "pystray", "python 3", "python3"),
    ),
    StackSignals(
        family="node", group="node",
        manifest=("package.json", "yarn.lock", "pnpm-lock.yaml", "package-lock.json"),
        extensions=(".js", ".jsx", ".mjs", ".cjs"),
        doc_keywords=("node.js", "nodejs", "npm install", "express", "package.json"),
    ),
    StackSignals(
        family="typescript", group="node",
        manifest=("tsconfig.json",),
        extensions=(".ts", ".tsx"),
        doc_keywords=("typescript", "ts-node"),
    ),
    StackSignals(
        family="dotnet", group="dotnet",
        manifest=("*.csproj", "*.sln", "*.fsproj", "nuget.config"),
        extensions=(".cs", ".fs", ".vb"),
        doc_keywords=(".net", "dotnet", "asp.net", "nuget", "c# "),
    ),
    StackSignals(
        family="go", group="go",
        manifest=("go.mod", "go.sum"),
        extensions=(".go",),
        doc_keywords=("golang", "go module"),
    ),
    StackSignals(
        family="ruby", group="ruby",
        manifest=("Gemfile", "Gemfile.lock", "*.gemspec"),
        extensions=(".rb",),
        doc_keywords=("ruby on rails", "bundler", "rubygems"),
    ),
    StackSignals(
        family="php", group="php",
        manifest=("composer.json", "composer.lock"),
        extensions=(".php",),
        doc_keywords=("composer", "laravel", "symfony", "php-fpm"),
    ),
    StackSignals(
        family="rust", group="rust",
        manifest=("Cargo.toml", "Cargo.lock"),
        extensions=(".rs",),
        doc_keywords=("cargo", "rustc", "crate"),
    ),
    StackSignals(
        family="dart", group="dart",
        manifest=("pubspec.yaml", "pubspec.lock"),
        extensions=(".dart",),
        doc_keywords=("flutter", "pub get", "dart sdk"),
    ),
)

# Weights and thresholds (tunable, documented for reviewers).
_W_MANIFEST = 5
_W_EXTENSION = 1
_W_DOC_KEYWORD = 2
# A family is "confidently identified" when its score clears this bar AND it is
# the clear leader over the runner-up.
_MIN_CONFIDENT_SCORE = 5
_LEADER_MARGIN = 1.5
# Cap the code scan so a huge legacy tree cannot stall a run start.
_MAX_SCANNED_FILES = 20000
_SKIP_DIRS = {".git", "node_modules", "target", "build", "dist", "__pycache__",
              ".venv", "venv", ".idea", ".gradle", "vendor", "bin", "obj"}


# ── Data classes ─────────────────────────────────────────────────────────────

@dataclass
class StackDetection:
    """Ranked detection for one side (code or docs)."""
    family: str = ""
    group: str = ""
    score: int = 0
    confident: bool = False
    scores: Dict[str, int] = field(default_factory=dict)
    evidence: List[str] = field(default_factory=list)


@dataclass
class CoherenceReport:
    verdict: str = VERDICT_UNKNOWN
    source: StackDetection = field(default_factory=StackDetection)      # from input/code
    documented: StackDetection = field(default_factory=StackDetection)  # from input/documentation
    reasons: List[str] = field(default_factory=list)
    transformation_declared: bool = False
    override_active: bool = False

    @property
    def is_blocked(self) -> bool:
        return self.verdict == VERDICT_BLOCKED

    def to_dict(self) -> Dict[str, object]:
        return {
            "verdict": self.verdict,
            "is_blocked": self.is_blocked,
            "source": {
                "family": self.source.family,
                "group": self.source.group,
                "confident": self.source.confident,
                "scores": self.source.scores,
                "evidence": self.source.evidence[:12],
            },
            "documented": {
                "family": self.documented.family,
                "group": self.documented.group,
                "confident": self.documented.confident,
                "scores": self.documented.scores,
                "evidence": self.documented.evidence[:12],
            },
            "reasons": self.reasons,
            "transformation_declared": self.transformation_declared,
            "override_active": self.override_active,
        }


# ── Detection helpers ────────────────────────────────────────────────────────

def _rank(scores: Dict[str, int], evidence_by_family: Dict[str, List[str]]) -> StackDetection:
    if not scores:
        return StackDetection()
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    top_family, top_score = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    group = next((s.group for s in STACK_SIGNALS if s.family == top_family), "")
    confident = (
        top_score >= _MIN_CONFIDENT_SCORE
        and (runner_up == 0 or top_score >= runner_up * _LEADER_MARGIN)
    )
    return StackDetection(
        family=top_family,
        group=group,
        score=top_score,
        confident=confident,
        scores=dict(ranked),
        evidence=evidence_by_family.get(top_family, []),
    )


def _matches_manifest(name: str, patterns: Tuple[str, ...]) -> Optional[str]:
    lower = name.lower()
    for pat in patterns:
        if pat.startswith("*."):
            if lower.endswith(pat[1:].lower()):
                return pat
        elif lower == pat.lower():
            return pat
    return None


def detect_stack_from_code(code_dir: Path) -> StackDetection:
    """Fingerprint the technology family of a legacy code tree."""
    scores: Dict[str, int] = {}
    evidence: Dict[str, List[str]] = {}
    if not code_dir.exists():
        return StackDetection()

    scanned = 0
    for root, dirs, files in os.walk(code_dir):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for fname in files:
            scanned += 1
            if scanned > _MAX_SCANNED_FILES:
                break
            for sig in STACK_SIGNALS:
                pat = _matches_manifest(fname, sig.manifest)
                if pat:
                    scores[sig.family] = scores.get(sig.family, 0) + _W_MANIFEST
                    evidence.setdefault(sig.family, []).append(f"manifest: {pat}")
                    continue
                ext = os.path.splitext(fname)[1].lower()
                if ext and ext in sig.extensions:
                    scores[sig.family] = scores.get(sig.family, 0) + _W_EXTENSION
                    ev = evidence.setdefault(sig.family, [])
                    tag = f"source files: *{ext}"
                    if tag not in ev:
                        ev.append(tag)
        if scanned > _MAX_SCANNED_FILES:
            break
    return _rank(scores, evidence)


def _gather_doc_text(project_root: Path) -> str:
    """Concatenate documentation prose available for keyword scanning."""
    parts: List[str] = []
    doc_dir = project_root / "input" / "documentation"
    if doc_dir.exists():
        scanned = 0
        for path in sorted(doc_dir.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in {".md", ".txt", ".rst", ".adoc"}:
                continue
            scanned += 1
            if scanned > 2000:
                break
            try:
                parts.append(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
    canonical = project_root / "pre-migration" / "documentation-index" / "canonical-model.json"
    if canonical.exists():
        try:
            parts.append(canonical.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    return "\n".join(parts).lower()


def detect_stack_from_docs(project_root: Path) -> StackDetection:
    """Fingerprint the technology family the documentation describes."""
    text = _gather_doc_text(project_root)
    if not text:
        return StackDetection()
    scores: Dict[str, int] = {}
    evidence: Dict[str, List[str]] = {}
    for sig in STACK_SIGNALS:
        for kw in sig.doc_keywords:
            hits = text.count(kw)
            if hits:
                scores[sig.family] = scores.get(sig.family, 0) + _W_DOC_KEYWORD * min(hits, 5)
                evidence.setdefault(sig.family, []).append(f'doc mentions "{kw}" (x{hits})')
        # Manifest filenames named in prose are also strong doc signals.
        for man in sig.manifest:
            if man.startswith("*."):
                continue
            hits = text.count(man.lower())
            if hits:
                scores[sig.family] = scores.get(sig.family, 0) + _W_DOC_KEYWORD * min(hits, 5)
                evidence.setdefault(sig.family, []).append(f'doc names build file "{man}" (x{hits})')
    return _rank(scores, evidence)


def _read_json(path: Path) -> Dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _transformation_declared(project_root: Path) -> bool:
    """True when a deliberate target-stack transformation is on record.

    This is recorded for observability only. It can explain why the selected
    target stack differs from the legacy stack, but it does not bypass a
    documentation-vs-code mismatch in the legacy inputs.
    """
    cfg = _read_json(project_root / "project.config.json")
    migration = cfg.get("migration") if isinstance(cfg.get("migration"), dict) else {}
    if bool(migration.get("declared_transformation")):
        return True
    ctx = _read_json(project_root / "pre-migration" / "migration-context.json")
    strategy = str(ctx.get("strategy") or "")
    # LEGACY_DOC_PREP means docs were derived from the code itself, so a
    # docs-vs-code family mismatch cannot arise from two different projects.
    return strategy == "LEGACY_DOC_PREP"


def _override_active(project_root: Path) -> bool:
    if str(os.environ.get("SEM_ALLOW_STACK_MISMATCH") or "").strip().lower() in {"1", "true", "yes"}:
        return True
    cfg = _read_json(project_root / "project.config.json")
    migration = cfg.get("migration") if isinstance(cfg.get("migration"), dict) else {}
    return bool(migration.get("allow_stack_mismatch"))


# ── Public evaluation ────────────────────────────────────────────────────────

_CACHE: Dict[str, Tuple[str, CoherenceReport]] = {}


def _legacy_source_root(project_root: Path) -> Path:
    from workspace import MigrationPaths

    try:
        from runtime_launcher_config import load_runtime_yaml
        raw = load_runtime_yaml(project_root)
    except (OSError, ValueError):
        raw = {}
    return MigrationPaths(project_root, raw).legacy_code


def _input_signature(project_root: Path) -> str:
    """Cheap fingerprint of the inputs so repeated calls (auto-runs) skip rescans."""
    parts: List[str] = []
    for p in (_legacy_source_root(project_root), project_root / "input/documentation",
              project_root / "pre-migration", project_root / "project.config.json"):
        rel = str(p)
        try:
            st = p.stat()
            parts.append(f"{rel}:{int(st.st_mtime)}:{st.st_size}")
        except OSError:
            parts.append(f"{rel}:-")
    return "|".join(parts)


def evaluate_coherence(project_root: Path, use_cache: bool = True) -> CoherenceReport:
    """Compare documented stack vs. legacy-code stack and return a verdict."""
    project_root = Path(project_root)
    key = str(project_root.resolve())
    if use_cache:
        sig = _input_signature(project_root)
        cached = _CACHE.get(key)
        if cached and cached[0] == sig:
            return cached[1]
    report = _evaluate_coherence_uncached(project_root)
    if use_cache:
        _CACHE[key] = (_input_signature(project_root), report)
    return report


def _evaluate_coherence_uncached(project_root: Path) -> CoherenceReport:
    source = detect_stack_from_code(_legacy_source_root(project_root))
    documented = detect_stack_from_docs(project_root)
    report = CoherenceReport(source=source, documented=documented)
    report.transformation_declared = _transformation_declared(project_root)
    report.override_active = _override_active(project_root)

    if not source.family and not documented.family:
        report.verdict = VERDICT_UNKNOWN
        report.reasons.append("Neither legacy code nor documentation yielded a recognizable technology signal.")
        return report

    if not (source.confident and documented.confident):
        report.verdict = VERDICT_REVIEW if (source.family and documented.family) else VERDICT_UNKNOWN
        report.reasons.append(
            "Technology family could not be confidently identified on both sides "
            f"(code={source.family or 'unknown'} confident={source.confident}; "
            f"docs={documented.family or 'unknown'} confident={documented.confident})."
        )
        return report

    if source.group == documented.group:
        report.verdict = VERDICT_COHERENT
        report.reasons.append(
            f"Documentation ({documented.family}) and legacy code ({source.family}) "
            f"belong to the same technology group ({source.group})."
        )
        return report

    # Confident on both sides, incompatible groups.
    report.reasons.append(
        f"Documentation describes a '{documented.family}' system while the legacy code "
        f"is '{source.family}' — incompatible technology groups "
        f"({documented.group} vs {source.group})."
    )
    if report.transformation_declared:
        report.reasons.append(
            "A target-stack transformation is declared, but transformation metadata "
            "does not bypass legacy documentation-vs-code coherence."
        )
    if report.override_active:
        report.reasons.append(
            "Stack-mismatch override metadata is active, but it cannot override a "
            "legacy documentation-vs-code mismatch."
        )

    report.verdict = VERDICT_BLOCKED
    report.reasons.append(
        "Per input-coherence policy, documentation and legacy code must match before "
        "any target-stack transformation is planned or implemented."
    )
    return report


# ── Report rendering (template with substituted, detected values) ────────────

def _evidence_block(det: StackDetection) -> str:
    if not det.evidence:
        return "  - (no concrete signals recorded)"
    return "\n".join(f"  - {line}" for line in det.evidence[:12])


def render_blocker_report(report: CoherenceReport, project_root: Optional[Path] = None) -> str:
    """Render an agnostic blocker report from the detected values.

    No technology name is hardcoded: every stack reference comes from the
    detection result, so the report describes whatever was actually found.
    """
    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    src = report.source
    doc = report.documented
    root_line = f"\n**Workspace:** `{project_root}`  " if project_root else ""
    source_label = str(_legacy_source_root(project_root)) if project_root else "the configured legacy source root"
    return f"""# 🚨 INPUT COHERENCE BLOCKER

**Generated:** {stamp}  {root_line}
**Verdict:** {report.verdict} — migration halted before task-pack generation

## Summary

The documentation and the legacy code describe **incompatible technology
families**. A migration cannot proceed until a human confirms the input sources,
because inference here produces code that compiles but solves the wrong problem.

| Aspect | Documentation | Legacy code |
|---|---|---|
| Detected family | **{doc.family or 'unknown'}** | **{src.family or 'unknown'}** |
| Technology group | {doc.group or 'unknown'} | {src.group or 'unknown'} |
| Confident detection | {doc.confident} | {src.confident} |

## Evidence — documentation ({doc.family or 'unknown'})
{_evidence_block(doc)}

## Evidence — legacy code ({src.family or 'unknown'})
{_evidence_block(src)}

## Why this blocks

{chr(10).join('- ' + r for r in report.reasons)}

## Resolution (human decision required)

1. Confirm `input/documentation/` and `{source_label}` belong to the **same project**.
   - If not, replace the mismatched folder and re-run intake.
2. If a deliberate target-stack transformation is intended, keep it declared in
   `project.config.json`, but first make the legacy documentation and legacy code
   describe the same source system. Target-stack mismatch does not block by itself.
3. Re-run the migration from a clean state once the input sources are verified.

---
*Generated by the stack-coherence gate (agnostic detector). Signals are
data-driven; add families in `scripts/stack_coherence.py:STACK_SIGNALS`.*
"""


def write_blocker_report(report: CoherenceReport, project_root: Path) -> Path:
    """Persist the rendered blocker report and return its path."""
    reports_dir = Path(project_root) / ".migration-reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out = reports_dir / f"coherence-blocker-{stamp}.md"
    out.write_text(render_blocker_report(report, project_root), encoding="utf-8")
    return out
