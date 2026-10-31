"""Per-stack pre-migration sub-orchestration.

A target stack may declare ``pre_migration`` tasks in its ``stack.manifest.yaml``.
Documentation validation records the tasks that have work (``write_plan``) and the
engine exposes them as a synthetic first module ("Stack pre-migration"): one
submodule per task, grouping all its units, run before every documented
submodule but outside the analyst -> backend/frontend -> validator -> fix flow.
Each task:

1. detects work units from the input evidence (``detector``);
2. skips units already promoted (re-installing them locally when missing and
   restoring their published sources under the generated root);
3. generates each missing unit with one agent into its directory under the
   generated root (``staging_dir``), using the stack recipe as prompt;
4. validates it with the stack-declared ``validate`` command and the
   completeness gate (every detected object is declared or recorded as a gap);
5. promotes it: copies it into ``promote_to`` (a workspace input directory),
   where the submodule flow reuses it as provided input, and keeps the sources
   under the generated root so the output repository publishes them.

A unit that cannot be generated after ``max_attempts`` blocks the migration.
Delete a promoted unit to regenerate it on the next run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml
from error_groups import BEST_EFFORT

PROMOTION_MARKER = ".sem-pre-migration.json"
PROMOTION_TARGETS = ("migrated_libraries",)
DEFAULT_MAX_ATTEMPTS = 3

LogFn = Callable[[str], None]
ShellFn = Callable[[str, Path], Tuple[int, str]]


@dataclass
class SchemaObject:
    kind: str
    name: str
    source: str


@dataclass
class WorkUnit:
    key: str
    label: str
    objects: List[SchemaObject] = field(default_factory=list)
    evidence: List[str] = field(default_factory=list)

    def of_kinds(self, kinds: Sequence[str]) -> List[SchemaObject]:
        wanted = {kind.upper() for kind in kinds}
        return [item for item in self.objects if item.kind in wanted]


@dataclass
class PreMigrationTask:
    id: str
    title: str
    detector: str
    agent: str
    recipe: Path
    unit_name: str
    staging_dir: str
    promote_to: str
    validate: str
    install: str = ""
    installed_check: str = ""
    required_kinds: List[str] = field(default_factory=list)
    declaration_glob: str = ""
    declaration_pattern: str = ""
    inventory_file: str = ""
    gap_marker: str = "NEEDS_REVIEW"
    exclude_on_promote: List[str] = field(default_factory=list)
    skills: List[str] = field(default_factory=list)
    max_attempts: int = DEFAULT_MAX_ATTEMPTS


@dataclass
class PreMigrationHooks:
    run_agent: Callable[[str, str, str], int]
    log: LogFn
    event: Callable[..., None] = lambda name, **extra: None
    phase: Callable[[str], None] = lambda phase: None
    interrupted: Callable[[], bool] = lambda: False
    run_shell: Optional[ShellFn] = None
    # Receives a JSON-safe snapshot of the running task (per-unit state) for the dashboard.
    progress: Callable[[Dict[str, Any]], None] = lambda snapshot: None


class _Progress:
    """Per-task unit states published through ``hooks.progress``."""

    def __init__(self, task: "PreMigrationTask", units: Sequence[Tuple[str, "WorkUnit"]], hooks: PreMigrationHooks) -> None:
        self._hooks = hooks
        self.snapshot: Dict[str, Any] = {
            "task": task.id,
            "title": task.title,
            "state": "running",
            "current": "",
            "units": [
                {
                    "unit": name, "schema": unit.label, "objects": len(unit.objects), "state": "pending",
                    "attempt": 0, "max_attempts": task.max_attempts, "detail": "", "report": "",
                }
                for name, unit in units
            ],
        }

    def _unit(self, name: str) -> Dict[str, Any]:
        return next(item for item in self.snapshot["units"] if item["unit"] == name)

    def unit(self, name: str, state: str, **fields: Any) -> None:
        item = self._unit(name)
        item.update(fields, state=state)
        self.snapshot["current"] = name
        self.publish()

    def finish(self, state: str) -> None:
        self.snapshot["state"] = state
        self.publish()

    def publish(self) -> None:
        try:
            self._hooks.progress(json.loads(json.dumps(self.snapshot)))
        except BEST_EFFORT:  # noqa: BLE001 - progress is informative and must never break the run
            pass


# ── Task loading ──────────────────────────────────────────────────────────────

def load_tasks(project_root: Path, project_config: Optional[Mapping[str, Any]] = None) -> List[PreMigrationTask]:
    """Pre-migration tasks declared by the active target stack manifest."""
    from target_stack import TargetStackRegistry

    stack = TargetStackRegistry(project_root, dict(project_config or {})).resolve()
    raw = stack.manifest.get("pre_migration") if isinstance(stack.manifest, dict) else None
    tasks: List[PreMigrationTask] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        completeness = item.get("completeness") if isinstance(item.get("completeness"), dict) else {}
        recipe = Path(str(item.get("recipe") or ""))
        tasks.append(PreMigrationTask(
            id=str(item["id"]),
            title=str(item.get("title") or item["id"]),
            detector=str(item.get("detector") or ""),
            agent=str(item.get("agent") or "backend"),
            recipe=recipe if recipe.is_absolute() else project_root / recipe,
            unit_name=str(item.get("unit_name") or "{unit_key}"),
            staging_dir=str(item.get("staging_dir") or "{task_id}/{unit_name}"),
            promote_to=str(item.get("promote_to") or ""),
            validate=str(item.get("validate") or ""),
            install=str(item.get("install") or ""),
            installed_check=str(item.get("installed_check") or ""),
            required_kinds=[str(kind).upper() for kind in completeness.get("required_kinds") or []],
            declaration_glob=str(completeness.get("declaration_glob") or ""),
            declaration_pattern=str(completeness.get("declaration_pattern") or ""),
            inventory_file=str(completeness.get("inventory_file") or ""),
            gap_marker=str(completeness.get("gap_marker") or "NEEDS_REVIEW"),
            exclude_on_promote=[str(name) for name in item.get("exclude_on_promote") or []],
            skills=[str(path) for path in item.get("skills") or []],
            max_attempts=max(1, int(item.get("max_attempts") or DEFAULT_MAX_ATTEMPTS)),
        ))
    return tasks


# ── Detectors ─────────────────────────────────────────────────────────────────

_IDENT = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_][\w$#]*)'
_QUALIFIED = rf"{_IDENT}(?:\s*\.\s*{_IDENT}){{0,2}}"
_CREATE_RE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?"
    r"(?:(?:NO\s+)?FORCE\s+|(?:NON)?EDITIONABLE\s+|(?:GLOBAL|PRIVATE|LOCAL)\s+TEMPORARY\s+|TEMP(?:ORARY)?\s+"
    r"|UNLOGGED\s+|MATERIALIZED\s+|RECURSIVE\s+)*"
    rf"(?P<kind>TABLE|VIEW|SEQUENCE)\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>{_QUALIFIED})",
    re.IGNORECASE,
)
_SCHEMA_SWITCH_RE = re.compile(
    rf"\bALTER\s+SESSION\s+SET\s+CURRENT_SCHEMA\s*=\s*(?P<oracle>{_IDENT})"
    rf"|\bSET\s+(?:CURRENT\s+)?SCHEMA\s*(?:=|TO)?\s*(?P<schema>'[^']+'|{_IDENT})"
    rf"|\bSET\s+search_path\s*(?:=|TO)\s*(?P<path>'[^']+'|{_IDENT})"
    rf"|^\s*USE\s+(?P<use>{_IDENT})",
    re.IGNORECASE | re.MULTILINE,
)
_COMMENT_RE = re.compile(r"/\*.*?\*/|--[^\n]*", re.DOTALL)


def _unquote(identifier: str) -> str:
    return identifier.strip().strip("'\"`[]").strip()


def _split_qualified(name: str) -> Tuple[str, str]:
    parts = [_unquote(part) for part in re.split(r"\s*\.\s*(?=(?:\"|`|\[|[A-Za-z_]))", name.strip())]
    parts = [part for part in parts if part]
    if not parts:
        return "", ""
    return (parts[-2] if len(parts) > 1 else ""), parts[-1]


def unit_key(schema: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", schema.lower()).strip("-") or "default"


def _default_schema(project_root: Path, project_config: Mapping[str, Any]) -> str:
    database = project_config.get("database") if isinstance(project_config.get("database"), dict) else {}
    configured = str(database.get("default_schema") or "").strip()
    if configured:
        return configured
    try:
        from project_setup import application_name

        return application_name(project_root) or "default"
    except BEST_EFFORT:  # noqa: BLE001 - the fallback only names the unit
        return "default"


def parse_ddl_objects(text: str, default_schema: str, source: str) -> List[Tuple[str, SchemaObject]]:
    """(schema, object) pairs for every CREATE TABLE/VIEW/SEQUENCE, honouring schema switches."""
    clean = _COMMENT_RE.sub(" ", text)
    events: List[Tuple[int, str, Any]] = []
    for match in _SCHEMA_SWITCH_RE.finditer(clean):
        value = next(group for group in match.groups() if group)
        events.append((match.start(), "switch", _unquote(value.split(",")[0])))
    for match in _CREATE_RE.finditer(clean):
        events.append((match.start(), "create", match))
    current = default_schema
    found: List[Tuple[str, SchemaObject]] = []
    for _, kind, payload in sorted(events, key=lambda item: item[0]):
        if kind == "switch":
            current = payload or current
            continue
        schema, name = _split_qualified(payload.group("name"))
        if name:
            found.append((schema or current, SchemaObject(payload.group("kind").upper(), name, source)))
    return found


def detect_ddl_schemas(project_root: Path, project_config: Mapping[str, Any]) -> List[WorkUnit]:
    """One unit per schema evidenced by DDL scripts in the database evidence root."""
    from db_evidence import classify_input_db

    report = classify_input_db(project_root)
    if report.no_database_declared:
        return []
    default_schema = _default_schema(project_root, project_config)
    units: Dict[str, WorkUnit] = {}
    seen: Dict[str, set] = {}
    for item in report.files:
        if item.artifact_kind not in {"direct_sql_script", "migration_artifact"} or item.sql_statement_count <= 0:
            continue
        path = Path(item.path)
        path = path if path.is_absolute() else project_root / path
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for schema, obj in parse_ddl_objects(text, default_schema, item.path):
            key = unit_key(schema)
            unit = units.setdefault(key, WorkUnit(key=key, label=schema))
            marker = (obj.kind, obj.name.upper())
            if marker in seen.setdefault(key, set()):
                continue
            seen[key].add(marker)
            unit.objects.append(obj)
            if item.path not in unit.evidence:
                unit.evidence.append(item.path)
    return [units[key] for key in sorted(units)]


DETECTORS: Dict[str, Callable[[Path, Mapping[str, Any]], List[WorkUnit]]] = {
    "ddl_schemas": detect_ddl_schemas,
}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _default_shell(command: str, cwd: Path) -> Tuple[int, str]:
    from stack_validation import _maven_env

    try:
        completed = subprocess.run(
            command, shell=True, cwd=str(cwd), env=_maven_env(), text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False,
        )
    except OSError as exc:
        return 127, str(exc)
    return completed.returncode, completed.stdout or ""


def _fingerprint(project_root: Path, evidence: Sequence[str]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(evidence):
        path = Path(rel) if Path(rel).is_absolute() else project_root / rel
        digest.update(rel.encode("utf-8"))
        try:
            digest.update(path.read_bytes())
        except OSError:
            continue
    return digest.hexdigest()


def _format(template: str, values: Mapping[str, str]) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), template)


def _tail(text: str, lines: int = 60) -> str:
    return "\n".join((text or "").strip().splitlines()[-lines:])


def _xml_text(element: Optional[ET.Element], name: str) -> str:
    if element is None:
        return ""
    for child in element:
        if child.tag.rsplit("}", 1)[-1] == name:
            return (child.text or "").strip()
    return ""


def maven_coordinates(pom: Path) -> Tuple[str, str, str]:
    try:
        root = ET.parse(pom).getroot()
    except (OSError, ET.ParseError):
        return "", "", ""
    parent = next((child for child in root if child.tag.rsplit("}", 1)[-1] == "parent"), None)
    group = _xml_text(root, "groupId") or _xml_text(parent, "groupId")
    version = _xml_text(root, "version") or _xml_text(parent, "version")
    return group, _xml_text(root, "artifactId"), version


def _maven_installed(unit_dir: Path) -> bool:
    group, artifact, version = maven_coordinates(unit_dir / "pom.xml")
    if not (group and artifact and version) or "${" in group + artifact + version:
        return False
    repository = Path(os.environ.get("SEM_MAVEN_LOCAL_REPOSITORY") or Path.home() / ".m2" / "repository")
    return (repository / Path(*group.split(".")) / artifact / version / f"{artifact}-{version}.pom").is_file()


INSTALLED_CHECKS: Dict[str, Callable[[Path], bool]] = {
    "maven_local_repository": _maven_installed,
}


# ── Prompt ────────────────────────────────────────────────────────────────────

def render_prompt(
    task: PreMigrationTask, unit: WorkUnit, unit_name: str, staging: Path, promoted: Path,
    project_root: Path, attempt: int, feedback: str,
) -> str:
    try:
        data = yaml.safe_load(task.recipe.read_text(encoding="utf-8"))
        body = data.get("prompt") if isinstance(data, dict) else ""
    except (OSError, yaml.YAMLError):
        body = ""
    body = str(body or f"Generate unit `{unit_name}` for pre-migration task `{task.id}` under `{staging}`.")
    objects = "\n".join(f"- {item.kind} {item.name} (`{item.source}`)" for item in unit.objects) or "- (none)"
    counts = ", ".join(
        f"{len([o for o in unit.objects if o.kind == kind])} {kind.lower()}(s)"
        for kind in sorted({o.kind for o in unit.objects})
    )
    values = {
        "task_id": task.id,
        "task_title": task.title,
        "unit_key": unit.key,
        "unit_package": re.sub(r"^(?=\d)", "s", re.sub(r"[^a-z0-9]", "", unit.key)) or "schema",
        "unit_label": unit.label,
        "unit_name": unit_name,
        "staging_dir": str(staging),
        "promote_dir": str(promoted),
        "evidence_files": "\n".join(f"- `{path}`" for path in unit.evidence) or "- (none)",
        "objects": objects,
        "object_counts": counts or "no objects",
        "required_kinds": ", ".join(task.required_kinds) or "all detected",
        "inventory_file": task.inventory_file,
        "gap_marker": task.gap_marker,
        "validate_command": task.validate,
        "skills": "\n".join(f"- `{project_root / path}`" for path in task.skills) or "- (none)",
        "project_root": str(project_root),
        "project_config_path": str(project_root / "project.config.json"),
    }
    for key, value in values.items():
        body = re.sub(r"\{\{\s*" + re.escape(key) + r"\s*\}\}", lambda m, v=value: v, body)
    header = [
        "## SMART EVOLUTION MIGRATION NON-INTERACTIVE EXECUTION CONTRACT",
        "",
        "- You are running inside the Smart Evolution Migration automated runner.",
        "- This invocation is non-interactive: never ask the user questions, never offer options, never wait for clarification.",
        f"- Execute the stack pre-migration task `{task.id}` for unit `{unit_name}` now; it runs before any submodule is migrated.",
        f"- Write only under `{staging}`; never modify `input/**`, other generated output or orchestration files.",
        "- Success is decided by the orchestrator checks on the files written to disk (build and completeness), not by conversational output.",
        f"- Attempt {attempt} of {task.max_attempts}.",
    ]
    if feedback:
        header += [
            "",
            "## PREVIOUS ATTEMPT REJECTED",
            "",
            f"Keep the files already in `{staging}` and fix only what the orchestrator rejected:",
            "",
            "```text",
            feedback.strip(),
            "```",
        ]
    return "\n".join(header) + "\n\n" + body.strip() + "\n"


# ── Checks and promotion ──────────────────────────────────────────────────────

def _normalize_name(raw: str) -> str:
    return _split_qualified(raw.replace("\\", ""))[1].upper()


def missing_objects(task: PreMigrationTask, unit: WorkUnit, staging: Path) -> List[SchemaObject]:
    """Required objects neither declared in the unit sources nor recorded as gaps."""
    required = unit.of_kinds(task.required_kinds) if task.required_kinds else list(unit.objects)
    if not required or not task.declaration_pattern:
        return []
    pattern = re.compile(task.declaration_pattern, re.IGNORECASE | re.DOTALL)
    declared: set = set()
    for path in staging.glob(task.declaration_glob or "**/*"):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in pattern.finditer(text):
            name = match.groupdict().get("name") or match.group(1)
            declared.add(_normalize_name(name))
    gap_lines: List[str] = []
    if task.inventory_file:
        try:
            gap_lines = [
                line for line in (staging / task.inventory_file).read_text(encoding="utf-8", errors="replace").splitlines()
                if task.gap_marker.lower() in line.lower()
            ]
        except OSError:
            gap_lines = []
    missing: List[SchemaObject] = []
    for item in required:
        if item.name.upper() in declared:
            continue
        token = re.compile(rf"(?<![\w$#]){re.escape(item.name)}(?![\w$#])", re.IGNORECASE)
        if any(token.search(line) for line in gap_lines):
            continue
        missing.append(item)
    return missing


def _promote(task: PreMigrationTask, staging: Path, promoted: Path, marker: Dict[str, Any]) -> None:
    excluded = set(task.exclude_on_promote)

    def ignore(directory: str, names: List[str]) -> List[str]:
        return [name for name in names if name in excluded] if Path(directory) == staging else []

    promoted.parent.mkdir(parents=True, exist_ok=True)
    temporary = promoted.parent / f".{promoted.name}.promoting"
    shutil.rmtree(temporary, ignore_errors=True)
    shutil.copytree(staging, temporary, ignore=ignore)
    (temporary / PROMOTION_MARKER).write_text(json.dumps(marker, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, promoted)


def _publish_sources(task: PreMigrationTask, promoted: Path, published: Path) -> bool:
    """Mirror a library promoted by this tool back under the generated root (output repository).

    Libraries provided by the customer (no promotion marker) are never published.
    """
    if not (promoted / PROMOTION_MARKER).is_file():
        return False
    excluded = {PROMOTION_MARKER, *task.exclude_on_promote}

    def ignore(directory: str, names: List[str]) -> List[str]:
        return [name for name in names if name in excluded] if Path(directory) == promoted else []

    published.parent.mkdir(parents=True, exist_ok=True)
    temporary = published.parent / f".{published.name}.publishing"
    shutil.rmtree(temporary, ignore_errors=True)
    shutil.copytree(promoted, temporary, ignore=ignore)
    shutil.rmtree(published, ignore_errors=True)
    os.replace(temporary, published)
    return True


def _ensure_installed(task: PreMigrationTask, unit_dir: Path, shell: ShellFn, log: LogFn) -> bool:
    check = INSTALLED_CHECKS.get(task.installed_check)
    if not task.install or check is None or check(unit_dir):
        return True
    log(f"pre-migration {task.id}: installing promoted {unit_dir.name} into the local repository")
    with tempfile.TemporaryDirectory(prefix="sem-pre-migration-") as tmp:
        copy = Path(tmp) / unit_dir.name
        shutil.copytree(unit_dir, copy, ignore=shutil.ignore_patterns(*task.exclude_on_promote))
        rc, output = shell(task.install, copy)
    if rc:
        log(f"pre-migration {task.id}: install of {unit_dir.name} failed (exit {rc}):\n{_tail(output)}")
        return False
    return True


def _write_failure_report(generated_root: Path, task: PreMigrationTask, unit_name: str, staging: Path, feedback: str) -> Path:
    report = generated_root / "reports" / "pre-migration" / task.id / f"{unit_name}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        f"# Pre-migration blocked: {task.title} · {unit_name}\n\n"
        f"The unit could not be generated after {task.max_attempts} attempt(s); the migration does not start.\n\n"
        f"- Generation directory (kept for inspection or manual fix): `{staging}`\n"
        f"- Re-run the migration to retry; delete the generation directory to start from scratch.\n\n"
        f"## Last rejection\n\n```text\n{feedback.strip()}\n```\n",
        encoding="utf-8",
    )
    return report


# ── Orchestration ─────────────────────────────────────────────────────────────

def _unit_name(task: PreMigrationTask, unit: WorkUnit) -> str:
    return _format(task.unit_name, {"task_id": task.id, "unit_key": unit.key})


def _first_line(text: str, limit: int = 240) -> str:
    line = next((item.strip() for item in text.splitlines() if item.strip()), "")
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _run_unit(
    task: PreMigrationTask, unit: WorkUnit, project_root: Path, generated_root: Path, target_root: Path,
    hooks: PreMigrationHooks, shell: ShellFn, progress: _Progress,
) -> bool:
    unit_name = _unit_name(task, unit)
    values = {"task_id": task.id, "unit_key": unit.key, "unit_name": unit_name}
    staging = generated_root / _format(task.staging_dir, values)
    promoted = target_root / unit_name
    log = hooks.log
    fingerprint = _fingerprint(project_root, unit.evidence)

    if promoted.exists():
        try:
            marker = json.loads((promoted / PROMOTION_MARKER).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            marker = {}
        if marker.get("evidence_sha256") and marker.get("evidence_sha256") != fingerprint:
            log(f"pre-migration {task.id}: evidence for {unit_name} changed since promotion; "
                f"delete {promoted} to regenerate it")
        hooks.event("pre_migration_unit_skipped", task=task.id, unit=unit_name, path=str(promoted))
        check = INSTALLED_CHECKS.get(task.installed_check)
        if task.install and check is not None and not check(promoted):
            progress.unit(unit_name, "installing", detail=f"`{task.install}` from {promoted}")
        if not _ensure_installed(task, promoted, shell, log):
            progress.unit(unit_name, "failed", detail=f"`{task.install}` failed for the promoted library")
            return False
        detail = f"already in {promoted}"
        if _publish_sources(task, promoted, staging):
            log(f"pre-migration {task.id}: {unit_name} sources published in {staging}")
            detail += f"; sources in {staging}"
        progress.unit(unit_name, "skipped", detail=detail)
        return True

    feedback = ""
    for attempt in range(1, task.max_attempts + 1):
        if hooks.interrupted():
            progress.unit(unit_name, "stopped")
            return False
        hooks.phase(f"pre-migration · {task.id} · {unit_name} ({attempt}/{task.max_attempts})")
        progress.unit(unit_name, "generating", attempt=attempt,
                      detail=f"previous attempt rejected: {_first_line(feedback)}" if feedback else "")
        log(f"pre-migration {task.id}: generating {unit_name} ({len(unit.objects)} objects) "
            f"attempt {attempt}/{task.max_attempts} -> {staging}")
        staging.mkdir(parents=True, exist_ok=True)
        prompt = render_prompt(task, unit, unit_name, staging, promoted, project_root, attempt, feedback)
        rc = hooks.run_agent(task.agent, prompt, f"{task.agent} · pre-migration {unit_name} ({attempt}/{task.max_attempts})")
        if hooks.interrupted():
            progress.unit(unit_name, "stopped")
            return False
        if rc:
            feedback = f"agent exited with {rc}"
            continue
        if task.validate:
            progress.unit(unit_name, "building", detail=f"`{task.validate}`")
            rc, output = shell(task.validate, staging)
            if rc:
                feedback = f"`{task.validate}` failed (exit {rc}) in {staging}:\n{_tail(output)}"
                log(f"pre-migration {task.id}: {unit_name} validation failed (exit {rc})")
                continue
        missing = missing_objects(task, unit, staging)
        if missing:
            feedback = (
                f"{len(missing)} object(s) are neither declared nor recorded as {task.gap_marker} gaps "
                f"in {task.inventory_file or 'the inventory'}:\n" + "\n".join(f"- {o.kind} {o.name}" for o in missing)
            )
            log(f"pre-migration {task.id}: {unit_name} incomplete ({len(missing)} objects missing)")
            continue
        marker = {
            "task": task.id,
            "unit": unit_name,
            "schema": unit.label,
            "objects": len(unit.objects),
            "evidence": unit.evidence,
            "evidence_sha256": fingerprint,
            "promoted_at": datetime.now(timezone.utc).isoformat(),
        }
        _promote(task, staging, promoted, marker)
        log(f"pre-migration {task.id}: {unit_name} copied to {promoted}; sources kept in {staging}")
        hooks.event("pre_migration_unit_promoted", task=task.id, unit=unit_name, path=str(promoted),
                    sources=str(staging), attempts=attempt)
        progress.unit(unit_name, "promoted", detail=f"copied to {promoted}; sources in {staging}")
        return True

    report = _write_failure_report(generated_root, task, unit_name, staging, feedback)
    log(f"pre-migration {task.id}: {unit_name} failed after {task.max_attempts} attempts; migration blocked. See {report}")
    hooks.event("pre_migration_unit_failed", task=task.id, unit=unit_name, report=str(report))
    progress.unit(unit_name, "failed", detail=_first_line(feedback), report=str(report))
    return False


def run_stack_pre_migration(
    project_root: Path,
    paths: Any,
    project_config: Optional[Mapping[str, Any]],
    hooks: PreMigrationHooks,
    task_id: str = "",
) -> bool:
    """Run the active stack's pre-migration tasks (only ``task_id`` when given). False blocks the migration."""
    project_root = Path(project_root)
    config = dict(project_config or {})
    shell = hooks.run_shell or _default_shell
    try:
        tasks = load_tasks(project_root, config)
    except BEST_EFFORT as exc:  # noqa: BLE001 - a broken manifest must not hide the cause
        hooks.log(f"pre-migration: could not load stack tasks: {exc}")
        return False
    if task_id:
        tasks = [task for task in tasks if task.id == task_id]
        if not tasks:
            hooks.log(f"pre-migration: task '{task_id}' is not declared by the active stack")
            return False
    for task in tasks:
        detector = DETECTORS.get(task.detector)
        if detector is None:
            hooks.log(f"pre-migration {task.id}: unknown detector '{task.detector}'")
            return False
        if task.promote_to not in PROMOTION_TARGETS:
            hooks.log(f"pre-migration {task.id}: unsupported promote_to '{task.promote_to}'")
            return False
        units = detector(project_root, config)
        if not units:
            if task_id:
                hooks.log(f"pre-migration {task.id}: no units detected in the current input; nothing to generate")
                _Progress(task, [], hooks).finish("completed")
            continue
        target_root = Path(getattr(paths, task.promote_to))
        progress = _Progress(task, [(_unit_name(task, unit), unit) for unit in units], hooks)
        progress.publish()
        hooks.event("pre_migration_started", task=task.id, units=[unit.key for unit in units])
        for unit in units:
            if not _run_unit(task, unit, project_root, Path(paths.generated_root), target_root, hooks, shell, progress):
                progress.finish("stopped" if hooks.interrupted() else "failed")
                return False
        progress.finish("completed")
        hooks.event("pre_migration_completed", task=task.id, units=[unit.key for unit in units])
    return True


def prepare_promoted_units(
    project_root: Path,
    paths: Any,
    project_config: Optional[Mapping[str, Any]],
    log: LogFn,
    shell: Optional[ShellFn] = None,
) -> bool:
    """Run start: make every unit promoted by this tool usable again.

    The local install does not survive a new container and the published sources do
    not survive an output reset, while the promoted unit in the workspace input does.
    Reinstalls missing units and restores missing sources; False blocks the run.
    """
    shell = shell or _default_shell
    try:
        tasks = load_tasks(Path(project_root), dict(project_config or {}))
    except BEST_EFFORT as exc:  # noqa: BLE001 - a broken manifest must not hide the cause
        log(f"pre-migration: could not load stack tasks: {exc}")
        return False
    for task in tasks:
        if task.promote_to not in PROMOTION_TARGETS:
            continue
        root = Path(getattr(paths, task.promote_to))
        for marker_path in sorted(root.glob(f"*/{PROMOTION_MARKER}")):
            unit_dir = marker_path.parent
            try:
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if marker.get("task") != task.id:
                continue
            if not _ensure_installed(task, unit_dir, shell, log):
                return False
            values = {"task_id": task.id, "unit_key": unit_key(str(marker.get("schema") or "")),
                      "unit_name": str(marker.get("unit") or unit_dir.name)}
            published = Path(paths.generated_root) / _format(task.staging_dir, values)
            if not published.exists() and _publish_sources(task, unit_dir, published):
                log(f"pre-migration {task.id}: {unit_dir.name} sources published in {published}")
    return True


# ── Migration plan: the pre-migration as the first submodule ─────────────────
# Documentation validation records the stack tasks that have work as one synthetic
# module placed before every documented module; each task is one submodule that
# groups all its units (1..n libraries). The engine runs it like any submodule.

PLAN_RELATIVE = Path("pre-migration") / "documentation-index" / "stack-pre-migration.json"
PLAN_MODULE_DIRECTORY = "00-Stack-pre-migration"
PLAN_MODULE_TITLE = "Stack pre-migration"


def _slug(value: str) -> str:
    return "-".join(re.findall(r"[A-Za-z0-9]+", value)) or "task"


def build_plan(project_root: Path, project_config: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Plan of the active stack's pre-migration tasks with work; None when there is nothing to do."""
    project_root = Path(project_root)
    config = dict(project_config or {})
    submodules: List[Dict[str, Any]] = []
    for task in load_tasks(project_root, config):
        detector = DETECTORS.get(task.detector)
        units = detector(project_root, config) if detector else []
        if not units:
            continue
        submodules.append({
            "task": task.id,
            "stem": f"{len(submodules) + 1:02d}-{_slug(task.title)}",
            "title": task.title,
            "agent": task.agent,
            "units": [
                {"unit": _unit_name(task, unit), "schema": unit.label, "objects": len(unit.objects), "evidence": unit.evidence}
                for unit in units
            ],
        })
    if not submodules:
        return None
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "module": {"directory": PLAN_MODULE_DIRECTORY, "title": PLAN_MODULE_TITLE},
        "submodules": submodules,
    }


def write_plan(project_root: Path, project_config: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Persist (or remove when empty) the plan next to the documentation index."""
    path = Path(project_root) / PLAN_RELATIVE
    plan = build_plan(project_root, project_config)
    if plan is None:
        path.unlink(missing_ok=True)
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return plan


def load_plan(project_root: Path) -> Optional[Dict[str, Any]]:
    try:
        plan = json.loads((Path(project_root) / PLAN_RELATIVE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(plan, dict) or not isinstance(plan.get("module"), dict) or not plan.get("submodules"):
        return None
    return plan


def plan_summary(plan: Optional[Mapping[str, Any]]) -> str:
    if not plan:
        return "Stack pre-migration: nothing to generate."
    parts = [
        f"{item['title']} ({len(item['units'])} unit(s): {', '.join(unit['unit'] for unit in item['units'])})"
        for item in plan["submodules"]
    ]
    return f"Stack pre-migration added as the first submodule(s): {'; '.join(parts)}."
