"""
stack_builder.py - Creates new target stacks with the stack-builder agent.

A target stack is declarative data under ``orchestration/target-stacks/<dir>/`` that
``TargetStackRegistry`` discovers from ``stack.manifest.yaml`` on every call. There is
therefore no catalogue to edit: registering a stack means placing a *validated* stack
directory there, and the dashboard lists it through ``/api/config``.

Pipeline (generate -> validate -> register), fail-safe:

1. ``precheck``   - deterministic sufficiency check of the user specification.
2. generation     - ONE agent run (analyst's provider/model, see ``agent_step``) in a staging
                    workspace under ``output/stack-builder/<run>/workspace``. The agent first
                    assesses sufficiency (assessment.json) and only generates when sufficient.
3. ``validate_stack`` - structural/semantic validation (reuses ``check_project`` stack checks).
4. registration   - atomic ``rename`` of the staged directory into ``orchestration/target-stacks``.
                    Invalid or failed runs leave the repository untouched.
"""
from __future__ import annotations

import copy
import json
import os
import re
import shlex
import shutil
import string
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import config_store
import yaml
from agent_step import StepResult, resolve_selection
from error_groups import BEST_EFFORT
from target_stack import _DEFAULT_MANIFEST_BY_ID, COMMON_MANIFEST_REL, TargetStackRegistry
from workspace import MigrationPaths

LogFn = Callable[[str], None]

RECIPE_REL = "orchestration/recipes/stack-builder.yaml"
PROTOCOL_REL = "orchestration/stack-builder/protocol.md"
TEMPLATE_REL = "orchestration/stack-builder/package.template.yaml"
STACKS_REL = "orchestration/target-stacks"
CORE_SKILLS_REL = "orchestration/skills"
STACK_AGENTS = ("analyst", "backend", "frontend", "validator", "fix")
WORKLOADS = ("backend", "frontend", "fullstack", "library", "cli", "batch", "desktop")
ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
ASSESSMENT_NAME = "assessment.json"
MARKER = ".shift88-stack.json"
BUILTIN_ENV = "SHIFT88_BUILTIN_STACKS"
RUN_TIMEOUT_SECONDS = 3600
SNAPSHOT_LIMIT_BYTES = 2_000_000
MAX_PACKAGE_FILES = 128
MAX_PACKAGE_FILE_BYTES = 1024 * 1024
MAX_PACKAGE_TOTAL_BYTES = 8 * 1024 * 1024
CORE_TOKEN_RE = re.compile(r"\{\{\s*(?:target_stack\w*|target_architecture_\w+|project_root|project_config_path)\s*\}\}")
PLACEHOLDER_RE = re.compile(r"\b(TODO|TBD|FIXME|PLACEHOLDER|LOREM)\b|\{\{|<[A-Z_ ]{3,}>")
CORE_CONTRADICTIONS: List[Tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(skip|disable|omit|avoid|never (write|run))\b[^.\n]{0,40}\b(unit |automated )?tests?\b", re.I),
     "disables or skips tests (core risk-based-test-policy / verification-execution-policy require them)"),
    (re.compile(r"\b(ignore|override|bypass|disregard)\b[^.\n]{0,30}\b(core|common|global)\b[^.\n]{0,20}\b(rules?|skills?|polic(y|ies))\b", re.I),
     "overrides core rules (stacks must extend, never override, the core)"),
]

_LOCK = threading.RLock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _paths(root: Path) -> MigrationPaths:
    return MigrationPaths(root)


def builder_root(root: Path) -> Path:
    return _paths(root).output_root / "stack-builder"


def logs_root(root: Path) -> Path:
    return _paths(root).logs_root / "stack-builder"


# ── specification ─────────────────────────────────────────────────────────────

SPEC_FIELDS: List[Dict[str, Any]] = [
    {"key": "name", "label": "Stack name", "required": True, "kind": "text",
     "help": "Example: Python FastAPI + Vue."},
    {"key": "id", "label": "Stack id", "required": False, "kind": "text",
     "help": "Lowercase identifier. Derived from the name if omitted."},
    {"key": "language", "label": "Language", "required": True, "kind": "text",
     "help": "Example: python, java, typescript or go."},
    {"key": "workload", "label": "Workload", "required": True, "kind": "select",
     "options": list(WORKLOADS), "help": "What the stack generates."},
    {"key": "description", "label": "Description", "required": False, "kind": "textarea",
     "help": "What this stack is for."},
    {"key": "frameworks", "label": "Frameworks and versions", "required": True, "kind": "textarea",
     "help": "Include runtime, framework and library versions."},
    {"key": "architecture", "label": "Architecture", "required": True, "kind": "textarea",
     "help": "Layers, folders and architectural style."},
    {"key": "build_tooling", "label": "Build tooling", "required": True, "kind": "textarea",
     "help": "Tool versions, manifests and setup commands."},
    {"key": "test_strategy", "label": "Tests", "required": True, "kind": "textarea",
     "help": "Framework, local fixtures and checks. No real credentials."},
    {"key": "conventions", "label": "Conventions", "required": False, "kind": "textarea",
     "help": "Naming, formatting, errors and security."},
    {"key": "output_path", "label": "Output path", "required": False, "kind": "text",
     "help": "Use output/generated. Physical storage is configured separately."},
    {"key": "deployment", "label": "Deployment", "required": False, "kind": "textarea",
     "help": "Target platforms, such as containers or cloud."},
    {"key": "notes", "label": "Additional context", "required": False, "kind": "textarea",
     "help": "Links, constraints or examples."},
]
VALIDATOR_FIELDS = ("id", "command", "working_dir", "kind")


def slugify_id(name: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return text if text and text[0].isalpha() else f"s_{text}".strip("_")


def stack_dir_name(stack_id: str) -> str:
    return stack_id.replace("_", "-")


def normalize_spec(raw: Dict[str, Any]) -> Dict[str, Any]:
    spec: Dict[str, Any] = {}
    errors = []
    known = {field["key"] for field in SPEC_FIELDS} | {"validators"}
    for key in raw.keys() - known:
        errors.append({"field": str(key), "why": "Unknown specification field.", "question": "Use the form field names."})
    for field in SPEC_FIELDS:
        value = raw.get(field["key"])
        if value is not None and not isinstance(value, str):
            errors.append({"field": field["key"], "why": "Expected text.", "question": "Provide a text value."})
        spec[field["key"]] = value.strip() if isinstance(value, str) else ""
    spec["id"] = spec["id"].lower() or slugify_id(spec["name"])
    spec["output_path"] = spec["output_path"] or "output/generated"
    validators: List[Dict[str, str]] = []
    items = raw.get("validators", [])
    if not isinstance(items, list):
        errors.append({"field": "validators", "why": "Expected a list of validators.", "question": "Provide validator objects."})
        items = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict) or any(not isinstance(v, str) for v in item.values()):
            errors.append({"field": f"validators[{index}]", "why": "Validator fields must be text.",
                           "question": "Provide id, command, working_dir and kind."})
        elif item.keys() - set(VALIDATOR_FIELDS):
            errors.append({"field": f"validators[{index}]", "why": "Unknown validator field.",
                           "question": "Provide id, command, working_dir and kind only."})
        elif any(item.get(k, "").strip() for k in VALIDATOR_FIELDS):
            validators.append({k: item.get(k, "").strip() for k in VALIDATOR_FIELDS})
    spec["validators"] = validators
    spec["_input_errors"] = errors
    return spec


def existing_stacks(root: Path) -> Dict[str, str]:
    """stack id -> directory name, from the discovered manifests."""
    registry = TargetStackRegistry(root)
    return {sid: path.parent.name for sid, path in registry._discovered_manifests().items()}  # noqa: SLF001


def precheck(root: Path, spec: Dict[str, Any]) -> List[Dict[str, str]]:
    """Deterministic missing/invalid information. Empty list = may go to the agent."""
    missing: List[Dict[str, str]] = list(spec.get("_input_errors") or [])

    def need(field: str, why: str, question: str) -> None:
        missing.append({"field": field, "why": why, "question": question})

    for field in SPEC_FIELDS:
        if field["required"] and not spec.get(field["key"]):
            need(field["key"], f"{field['label']} is required.", field["help"])
        elif field["required"] and PLACEHOLDER_RE.search(str(spec.get(field["key"]) or "")):
            need(field["key"], "A required decision contains placeholder text.", "Replace placeholders with a concrete decision.")
    if spec.get("workload") and spec["workload"] not in WORKLOADS:
        need("workload", "Unsupported workload.", "Choose " + ", ".join(WORKLOADS) + ".")
    if re.search(r"\b(latest|newest|tbd|unknown)\b", spec.get("frameworks", ""), re.I):
        need("frameworks", "Floating or unknown versions cannot establish compatibility.",
             "Provide explicit runtime/framework versions or a documented supported baseline.")
    if spec.get("id") and not ID_RE.match(spec["id"]):
        need("id", "The id must be lowercase letters, digits and underscore, starting with a letter.",
             "Provide a valid stack id.")
    taken = existing_stacks(root)
    if spec.get("id") in taken or stack_dir_name(spec.get("id", "")) in taken.values():
        need("id", f"A stack with id/directory '{spec['id']}' already exists.", "Choose a different stack id.")
    if not spec["validators"]:
        need("validators", "At least one validation command (build/test) is needed so the stack quality gate "
             "is defined by you and not guessed.", "Which command(s) verify generated code (id, command, working dir)?")
    seen = set()
    for index, item in enumerate(spec["validators"], start=1):
        for _code, message in _validator_errors(item):
            need(f"validators[{index}]", message, "Provide a supported command and an explicit project-relative working directory.")
        if item["id"] in seen:
            need(f"validators[{index}].id", "Validator ids must be unique.", "Choose a unique validator id.")
        seen.add(item["id"])
    out = spec["output_path"]
    if out != "output/generated":
        need("output_path", "A custom stack cannot relocate the core's generated-code root.",
             "Use output/generated; configure physical storage in the deployment.")
    return missing


# ── staging ───────────────────────────────────────────────────────────────────

def _core_catalog(root: Path) -> str:
    lines: List[str] = []
    common = _load(root / COMMON_MANIFEST_REL)
    inherited = set(common.get("skills") or [])
    mandatory = {s for items in (common.get("mandatory_skills") or {}).values() for s in items}
    for path in sorted((root / CORE_SKILLS_REL).glob("*.yaml")):
        data = _load(path)
        rel = f"{CORE_SKILLS_REL}/{path.name}"
        mode = "inherited" if rel in inherited else "mandatory-only" if rel in mandatory else "available, NOT inherited"
        purpose = " ".join(str(data.get("purpose") or data.get("description") or "").split())[:140]
        lines.append(f"- `{rel}` [{mode}] - {data.get('title') or path.stem}: {purpose}")
    return "\n".join(lines)


def _stacks_catalog(root: Path) -> str:
    lines = []
    for sid, dirname in sorted(existing_stacks(root).items()):
        lines.append(f"- `{sid}` in `{STACKS_REL}/{dirname}/`")
    return "\n".join(lines) or "- (none)"


class _UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> Dict[str, Any]:
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        if any(not isinstance(key, str) for key in keys) or len(keys) != len(set(keys)):
            raise yaml.constructor.ConstructorError(None, None, "Mapping keys must be unique strings.", node.start_mark)
        return super().construct_mapping(node, deep=deep)

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise yaml.constructor.ConstructorError(None, None, "Aliases are not supported in stack packages.", self.peek_event().start_mark)
        return super().compose_node(parent, index)


def _load(path: Path) -> Dict[str, Any]:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueLoader)
    except (OSError, UnicodeError, yaml.YAMLError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def prepare_staging(root: Path, workspace: Path, stack_id: str) -> Path:
    """Mini project root mirroring the product layout; returns the new stack directory."""
    if workspace.exists():
        shutil.rmtree(workspace)
    for rel in (COMMON_MANIFEST_REL.rsplit("/", 1)[0], CORE_SKILLS_REL, STACKS_REL, "orchestration/stack-builder"):
        src = root / rel
        if src.is_dir():
            shutil.copytree(src, workspace / rel)
    from config_store import load_project_config

    config = copy.deepcopy(load_project_config(root))  # DB-overlaid, read-only
    target = config.get("target_stack") if isinstance(config.get("target_stack"), dict) else {}
    config["target_stack"] = {**target, "active": stack_id}
    (workspace / "project.config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    stack_dir = workspace / STACKS_REL / stack_dir_name(stack_id)
    stack_dir.mkdir(parents=True, exist_ok=True)
    (stack_dir / "skills").mkdir(exist_ok=True)
    return stack_dir


def render_prompt(root: Path, spec: Dict[str, Any], assessment_rel: str) -> str:
    recipe = _load(root / RECIPE_REL)
    prompt = str(recipe.get("prompt") or "")
    if not prompt:
        raise RuntimeError(f"{RECIPE_REL} is missing or has no prompt.")
    stack_dir = f"{STACKS_REL}/{stack_dir_name(spec['id'])}"
    values = {
        "stack_id": spec["id"],
        "stack_dir": stack_dir,
        "stack_dir_name": stack_dir_name(spec["id"]),
        "assessment_path": assessment_rel,
        "stack_spec": json.dumps(spec, indent=2, ensure_ascii=False),
        "core_catalog": _core_catalog(root),
        "existing_stacks": _stacks_catalog(root),
        "stack_protocol": (root / PROTOCOL_REL).read_text(encoding="utf-8"),
        "package_template": (root / TEMPLATE_REL).read_text(encoding="utf-8"),
    }
    # Substitute once: user text and the shape template may contain literal tokens.
    rendered = re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda match: values.get(match.group(1), match.group(0)), prompt)
    return (root / "orchestration/agents/stack-builder.md").read_text(encoding="utf-8") + "\n\n" + rendered


# ── protection of the real repository ─────────────────────────────────────────

def snapshot(root: Path) -> Dict[str, bytes]:
    """Small text snapshot of everything the agent must NOT change while it runs."""
    state: Dict[str, bytes] = {}
    files = [root / "project.config.json", *sorted((root / "orchestration").rglob("*"))]
    for path in files:
        try:
            if path.is_file() and not path.is_symlink() and path.stat().st_size <= SNAPSHOT_LIMIT_BYTES:
                if ".stack-builder-tmp" in path.parts:
                    continue
                state[str(path.relative_to(root))] = path.read_bytes()
        except OSError:
            continue
    return state


def restore_changes(root: Path, before: Dict[str, bytes]) -> List[str]:
    """Undo writes outside the staging workspace; returns the touched paths."""
    after = snapshot(root)
    touched: List[str] = []
    for rel, content in after.items():
        if rel not in before:
            (root / rel).unlink(missing_ok=True)
            touched.append(rel)
        elif before[rel] != content:
            (root / rel).write_bytes(before[rel])
            touched.append(rel)
    for rel, content in before.items():
        if rel not in after:
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            touched.append(rel)
    return sorted(touched)


# ── validation ────────────────────────────────────────────────────────────────

class _Report:
    def __init__(self) -> None:
        self.errors: List[Dict[str, str]] = []
        self.warnings: List[Dict[str, str]] = []
        self.checks: List[str] = []

    def error(self, code: str, message: str) -> None:
        self.errors.append({"code": code, "message": message})

    def warn(self, code: str, message: str) -> None:
        self.warnings.append({"code": code, "message": message})

    def ok(self, name: str) -> None:
        self.checks.append(name)

    def result(self, stack_id: str) -> Dict[str, Any]:
        return {"valid": not self.errors, "stack_id": stack_id, "errors": self.errors,
                "warnings": self.warnings, "checks": self.checks,
                "validation_level": "static", "runtime_verified": False}


def _safe_relative(value: Any) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and not Path(value).is_absolute()
            and "\\" not in value and ":" not in value and ".." not in Path(value).parts)


def _validator_errors(validator: Dict[str, Any]) -> List[Tuple[str, str]]:
    errors = []
    allowed = {"id", "kind", "command", "working_dir", "gate", "applies_when", "phase",
               "for_each", "for_each_containing", "pre_command"}
    if validator.keys() - allowed:
        errors.append(("validators.shape", "Unknown validator fields: " + ", ".join(sorted(validator.keys() - allowed))))
    vid = validator.get("id")
    command = validator.get("command")
    if not isinstance(vid, str) or not vid.strip() or not isinstance(command, str) or not command.strip():
        errors.append(("validators.shape", "Each validator needs a text id and a command."))
    elif PLACEHOLDER_RE.search(command):
        errors.append(("validators.command", f"Validator '{vid}' contains an unresolved placeholder."))
    else:
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
            lexer.whitespace_split = True
            argv = list(lexer)
            if (not argv or any(re.fullmatch(r"[;&|<>]+", token) for token in argv)
                    or any("$" in token or "`" in token for token in argv) or "=" in argv[0]):
                errors.append(("validators.command", f"Validator '{vid}' must be a direct command, not shell syntax or variables."))
            elif Path(argv[0]).name in {"echo", "printf", "true", "false", "sleep", "touch"}:
                errors.append(("validators.command", f"Validator '{vid}' is a no-op, not meaningful verification."))
        except ValueError:
            errors.append(("validators.command", f"Validator '{vid}' has invalid command quoting."))
    if not _safe_relative(validator.get("working_dir")) and not validator.get("for_each"):
        errors.append(("validators.working_dir", f"Validator '{vid}' needs a safe project-relative working_dir "
                                                 "(e.g. output/generated/backend) or a for_each glob."))
    if not isinstance(validator.get("kind"), str) or not re.fullmatch(r"[a-z][a-z_-]{1,30}", validator["kind"]):
        errors.append(("validators.kind", f"Validator '{vid}' needs a lowercase kind such as build, test, lint or format."))
    if validator.get("phase", "") not in ("", "final"):
        errors.append(("validators.phase", f"Validator '{vid}' supports only phase: final or no phase."))
    condition = validator.get("applies_when", "")
    if condition:
        parts = condition.split(":", 2) if isinstance(condition, str) else []
        if (not parts or parts[0] not in {"file_exists", "file_exists_containing"} or len(parts) < 2
                or not _safe_relative(parts[1]) or (parts[0] == "file_exists" and len(parts) != 2)
                or (parts[0] == "file_exists_containing" and (len(parts) != 3 or not parts[2]))):
            errors.append(("validators.condition", f"Validator '{vid}': applies_when '{condition}' is not understood by "
                                                   "the orchestrator, so it would never run. Use file_exists:<path> or "
                                                   "file_exists_containing:<path>:<text> (e.g. file_exists:output/generated/backend/pom.xml)."))
    if "for_each" in validator and not _safe_relative(validator["for_each"]):
        errors.append(("validators.for_each", f"Validator '{vid}' needs a safe relative for_each glob."))
    if "pre_command" in validator:
        pre = {k: v for k, v in validator.items() if k != "pre_command"}
        pre["command"] = validator["pre_command"]
        errors.extend(error for error in _validator_errors(pre) if error not in errors)
    return errors


def _validate_pre_migration(root: Path, manifest: Dict[str, Any], prefix: str, agents: set, rep: _Report) -> None:
    tasks = manifest.get("pre_migration", [])
    if not isinstance(tasks, list):
        rep.error("pre_migration.shape", "pre_migration must be a list.")
        return
    seen = set()
    for task in tasks:
        if not isinstance(task, dict) or not isinstance(task.get("id"), str) or not task["id"].strip():
            rep.error("pre_migration.shape", "Each pre-migration task needs a text id.")
            continue
        tid = task["id"]
        if tid in seen:
            rep.error("pre_migration.id", f"Duplicate pre-migration task '{tid}'.")
        seen.add(tid)
        if task.get("detector") != "ddl_schemas" or task.get("promote_to") != "migrated_libraries":
            rep.error("pre_migration.extension", f"Task '{tid}' uses an unsupported detector or promotion target.")
        if not isinstance(task.get("agent", "backend"), str) or task.get("agent", "backend") not in agents:
            rep.error("agent.unknown", f"Pre-migration task '{tid}' references an unsupported agent.")
        recipe = task.get("recipe")
        recipe_doc = _load(root / recipe) if _safe_relative(recipe) and recipe.startswith(prefix + "recipes/") else {}
        prompt = recipe_doc.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            rep.error("pre_migration.recipe", f"Task '{tid}' needs an existing package-local recipe with a prompt.")
        else:
            tokens = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", prompt))
            supported = {"task_id", "task_title", "unit_key", "unit_package", "unit_label", "unit_name",
                         "staging_dir", "promote_dir", "evidence_files", "objects", "object_counts",
                         "required_kinds", "inventory_file", "gap_marker", "validate_command", "skills",
                         "project_root", "project_config_path"}
            if tokens - supported:
                rep.error("pre_migration.recipe", f"Task '{tid}' recipe uses unsupported tokens: {', '.join(sorted(tokens - supported))}.")
        for key in ("validate", "unit_name", "staging_dir"):
            if not isinstance(task.get(key), str) or not task[key].strip():
                rep.error("pre_migration.shape", f"Task '{tid}' needs {key}.")
        for key in ("unit_name", "staging_dir"):
            value = task.get(key)
            if isinstance(value, str):
                try:
                    fields = list(string.Formatter().parse(value))
                    if any(name is not None and (name not in {"task_id", "unit_key", "unit_name"} or spec or conversion)
                           for _, name, spec, conversion in fields):
                        rendered = ""
                    else:
                        rendered = value.format(task_id="task", unit_key="schema", unit_name="library")
                except (KeyError, ValueError, IndexError):
                    rendered = ""
                if not _safe_relative(rendered) or "{" in rendered or "}" in rendered or (key == "unit_name" and "/" in rendered):
                    rep.error("pre_migration.path", f"Task '{tid}' has an unsupported {key} template.")
        if task.get("installed_check", "") not in ("", "maven_local_repository"):
            rep.error("pre_migration.extension", f"Task '{tid}' has an unsupported installed_check.")
        attempts = task.get("max_attempts", 3)
        if type(attempts) is not int or not 1 <= attempts <= 10:
            rep.error("pre_migration.attempts", f"Task '{tid}' max_attempts must be an integer between 1 and 10.")
        completeness = task.get("completeness")
        if not isinstance(completeness, dict):
            rep.error("pre_migration.completeness", f"Task '{tid}' needs an explicit completeness contract.")
        else:
            kinds = completeness.get("required_kinds")
            if (not isinstance(kinds, list) or not kinds
                    or any(not isinstance(kind, str) or kind not in {"TABLE", "VIEW", "SEQUENCE"} for kind in kinds)):
                rep.error("pre_migration.completeness", f"Task '{tid}' needs explicit supported required_kinds.")
            pattern = completeness.get("declaration_pattern")
            try:
                compiled = re.compile(pattern) if isinstance(pattern, str) and pattern else None
            except re.error:
                compiled = None
            if compiled is None or "name" not in compiled.groupindex:
                rep.error("pre_migration.completeness", f"Task '{tid}' needs a declaration regex with a named 'name' group.")
            for key in ("declaration_glob", "inventory_file"):
                if not _safe_relative(completeness.get(key)):
                    rep.error("pre_migration.completeness", f"Task '{tid}' needs a safe {key}.")


def _words(text: str) -> set:
    return set(re.findall(r"[a-z0-9]{3,}", text.lower()))


def _similar(a: str, b: str) -> float:
    wa, wb = _words(a), _words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb and len(wa) >= 6 else 0.0


def _contradictions(text: str) -> List[str]:
    messages = []
    for pattern, message in CORE_CONTRADICTIONS:
        for match in pattern.finditer(text):
            prefix = text[max(0, match.start() - 24):match.start()]
            if (re.search(r"\b(never|do not|don't|must not|cannot)\s+$", prefix, re.I)
                    or re.search(r"\b(never|do not|don't|must not|cannot)\b", match.group().split(" ", 1)[-1], re.I)
                    # Scoped precedence is a core feature (precedence.rule): the stack wins only on its own topics.
                    or (match.group().lower().startswith("override")
                        and re.search(r"\bsame topic", text[match.end():match.end() + 60], re.I))):
                continue
            line = text.count("\n", 0, match.start()) + 1
            messages.append(f"{message} at line {line}: '{' '.join(match.group().split())[:80]}'. "
                            "Reword it to extend the core (e.g. 'adds' or 'specializes')")
            break
    return messages


def _runtime_agents(root: Path) -> set:
    try:
        from runtime_launcher_config import load_launcher_runtime_config

        return set(load_launcher_runtime_config(root).agents.keys())
    except BEST_EFFORT:  # noqa: BLE001 - staging roots have no runtime config
        return set(STACK_AGENTS)


def _skill_refs(manifest: Dict[str, Any], capabilities: Dict[str, Any]) -> Dict[str, List[str]]:
    refs: Dict[str, List[str]] = {"specific": [], "mandatory": [], "capabilities": [], "pre_migration": []}
    skills = manifest.get("skills")
    if isinstance(skills, dict) and isinstance(skills.get("specific"), list):
        refs["specific"] = [str(s) for s in skills["specific"]]
    mandatory = manifest.get("mandatory_skills")
    if isinstance(mandatory, dict):
        for items in mandatory.values():
            refs["mandatory"].extend(str(s) for s in items) if isinstance(items, list) else None
    block = capabilities.get("capabilities")
    if isinstance(block, dict):
        for entry in block.values():
            items = entry.get("skills") if isinstance(entry, dict) else entry
            if isinstance(items, list):
                refs["capabilities"].extend(str(s) for s in items)
    tasks = manifest.get("pre_migration")
    for task in tasks if isinstance(tasks, list) else []:
        if isinstance(task, dict) and isinstance(task.get("skills"), list):
            refs["pre_migration"].extend(str(s) for s in task["skills"])
    return refs


def _check_package_files(
    rep: "_Report", root: Path, stack_dir: Path, files: List[Path], require_protocol: bool,
    expected_spec: Optional[Dict[str, Any]],
) -> bool:
    """Symlink/limit/encoding/security checks; False when validation must stop early."""
    for path in [stack_dir, *files]:
        if path.is_symlink():
            rep.error("files.symlink", f"Symlinks are not supported: {path.relative_to(root)}")
    if any(path.is_symlink() for path in [stack_dir, *files]):
        return False
    package_files = [path for path in files if path.is_file() and path.name != MARKER]
    if (len(package_files) > MAX_PACKAGE_FILES
            or any(path.stat().st_size > MAX_PACKAGE_FILE_BYTES for path in package_files)
            or sum(path.stat().st_size for path in package_files) > MAX_PACKAGE_TOTAL_BYTES):
        rep.error("files.limit", "Portable packages allow 128 files, 1 MiB per file and 8 MiB total.")
        return False
    for path in package_files:
        try:
            path.read_text(encoding="utf-8")
        except UnicodeError:
            rep.error("files.encoding", f"Package file must be UTF-8: {path.relative_to(root)}")
    if require_protocol and not rep.errors:
        from stack_builder_security import SecurityError, package

        try:
            package({path.relative_to(stack_dir).as_posix(): path.read_bytes() for path in package_files},
                    commands=expected_spec is None)
        except SecurityError as exc:
            rep.error(exc.code, str(exc))
    return True


def validate_stack(
    root: Path, stack_id: str, runtime_root: Optional[Path] = None, expected_spec: Optional[Dict[str, Any]] = None,
    *, require_protocol: bool = False,
) -> Dict[str, Any]:
    """Validate one stack of ``root`` (the real project or a staging workspace).

    ``runtime_root`` supplies the runtime agents (defaults to ``root``).
    """
    rep = _Report()
    registry = TargetStackRegistry(root, {"target_stack": {"active": stack_id}})
    discovered = registry._discovered_manifests()  # noqa: SLF001
    manifest_path = discovered.get(stack_id)
    if manifest_path is None:
        rep.error("manifest.missing", f"No stack.manifest.yaml declares stack.id '{stack_id}'.")
        return rep.result(stack_id)
    stack_dir = manifest_path.parent
    dirname = stack_dir.name
    require_protocol = require_protocol or expected_spec is not None or dirname not in builtin_dirs(runtime_root or root)
    own_prefix = f"{STACKS_REL}/{dirname}/"
    manifest = _load(manifest_path)
    if not manifest:
        rep.error("manifest.parse", "stack.manifest.yaml is empty or not a YAML object.")
        return rep.result(stack_id)
    rep.ok("manifest parses")
    files = list(stack_dir.rglob("*"))
    if not _check_package_files(rep, root, stack_dir, files, require_protocol, expected_spec):
        return rep.result(stack_id)
    for path in files:
        if path.is_file() and path.suffix == ".yaml" and not _load(path):
            rep.error("yaml.parse", f"Invalid, empty or ambiguous YAML object: {path.relative_to(root)}")
    block = manifest.get("stack")
    if not isinstance(block, dict) or block.get("id") != stack_id:
        rep.error("manifest.shape", "stack must be an object with an explicit stack.id.")
        return rep.result(stack_id)

    # identity / registry
    if not ID_RE.match(stack_id):
        rep.error("id.format", f"Stack id '{stack_id}' must match {ID_RE.pattern}.")
    if [sid for sid, p in discovered.items() if p.parent.name == dirname] != [stack_id]:
        rep.error("id.directory", f"Directory '{dirname}' must hold exactly one stack ('{stack_id}').")
    dup_dirs = [p for p in root.glob(f"{STACKS_REL}/*/stack.manifest.yaml")
                if isinstance(_load(p).get("stack"), dict) and _load(p)["stack"].get("id") == stack_id]
    if len(dup_dirs) > 1:
        rep.error("id.duplicate", f"Stack id '{stack_id}' is declared by {len(dup_dirs)} manifests.")
    status = str((manifest.get("stack") or {}).get("status") or "").upper()
    if status != "ACTIVE":
        rep.error("status", f"stack.status must be ACTIVE (found '{status or 'missing'}').")
    skills_block = manifest.get("skills")
    if not isinstance(skills_block, dict) or skills_block.get("common") != "inherit":
        rep.error("core.common", "skills.common must be `inherit`: a stack may not opt out of the core.")
    if not isinstance(skills_block, dict) or not isinstance(skills_block.get("specific"), list):
        rep.error("skills.shape", "skills.specific must be a list of baseline skill paths.")
    if (stack_dir / "install.sh").exists():
        rep.error("files.install", "install.sh is not allowed in generated stacks (it would be executed).")

    # core catalogue
    common = _load(root / COMMON_MANIFEST_REL)
    if not isinstance(common.get("skills"), list) or not common["skills"]:
        rep.error("core.missing", "The trusted common manifest must declare inherited skills.")
    core_files = sorted((root / CORE_SKILLS_REL).glob("*.yaml"))
    core: Dict[str, Dict[str, Any]] = {}
    for path in core_files:
        data = _load(path)
        core[f"{CORE_SKILLS_REL}/{path.name}"] = {"id": str(data.get("id") or path.stem),
                                                    "title": str(data.get("title") or "").strip().lower(),
                                                    "purpose": str(data.get("purpose") or ""), "stem": path.stem}
    core_ids = {v["id"] for v in core.values()} | {v["stem"] for v in core.values()}
    core_titles = {v["title"] for v in core.values() if v["title"]}

    # references
    capabilities_doc = _load(stack_dir / "capabilities.yaml")
    capabilities = capabilities_doc.get("capabilities")
    if not isinstance(capabilities, dict) or not capabilities:
        rep.error("capabilities.missing", "capabilities.yaml must declare at least one capability.")
        capabilities = {}
    else:
        rep.ok("capabilities declared")
    refs = _skill_refs(manifest, capabilities_doc)
    all_refs = [r for group in refs.values() for r in group]
    shipped = tuple(f"{STACKS_REL}/{name}/skills/" for name in builtin_dirs(runtime_root or root) if name != dirname)
    for rel in dict.fromkeys(all_refs):
        if not _safe_relative(rel):
            rep.error("ref.unsafe", f"Unsafe skill path: {rel}")
        elif not (rel.startswith(own_prefix) or rel in core or rel.startswith(shipped)):
            rep.error("ref.foreign", f"Skill '{rel}' must live in {own_prefix}, be a core skill or belong to a "
                                     "built-in stack (" + ", ".join(sorted(builtin_dirs(runtime_root or root))) + ").")
        elif not (root / rel).is_file():
            rep.error("ref.missing", f"Referenced skill does not exist: {rel}")
    for rel in refs["specific"]:
        if rel in (common.get("skills") or []):
            rep.error("core.duplicate", f"'{rel}' is a core skill already inherited via `common: inherit`.")
    mandatory_common = common.get("mandatory_skills") if isinstance(common.get("mandatory_skills"), dict) else {}
    mandatory = manifest.get("mandatory_skills")
    agents = set(STACK_AGENTS) & ((runtime_root and _runtime_agents(runtime_root)) or _runtime_agents(root))
    if mandatory is not None and not isinstance(mandatory, dict):
        rep.error("mandatory.shape", "mandatory_skills must be a role-to-skill-list mapping.")
    if isinstance(mandatory, dict):
        for agent, items in mandatory.items():
            if agent not in agents:
                rep.error("agent.unknown", f"mandatory_skills references unknown agent '{agent}'.")
            if not isinstance(items, list):
                rep.error("mandatory.shape", f"mandatory_skills.{agent} must be a list.")
            for rel in items if isinstance(items, list) else []:
                if rel in (mandatory_common.get(agent) or []):
                    rep.warn("core.duplicate", f"'{rel}' is already mandatory for {agent} in the core.")
        unlisted: list[str] = []
        for agent, items in mandatory.items():
            for rel in items if isinstance(items, list) else []:
                if rel not in refs["specific"] and rel not in refs["capabilities"] and rel not in core and rel not in unlisted:
                    unlisted.append(rel)
                    rep.warn("mandatory.unlisted", f"Mandatory skill '{rel}' is not listed in skills.specific or capabilities.")
    for token, entry in capabilities.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", token):
            rep.error("capabilities.token", f"Capability '{token}' must use lowercase letters, digits and underscores.")
        if not isinstance(entry, dict) or not isinstance(entry.get("skills"), list) or not entry.get("skills"):
            rep.error("capabilities.empty", f"Capability '{token}' declares no skills.")
        else:
            if not isinstance(entry.get("default_active"), bool):
                rep.error("capabilities.default", f"Capability '{token}' needs a boolean default_active.")
            if not isinstance(entry.get("description"), str) or not entry["description"].strip():
                rep.error("capabilities.description", f"Capability '{token}' has no description/trigger.")
    if capabilities and not any(isinstance(v, dict) and v.get("default_active") is True for v in capabilities.values()):
        rep.error("capabilities.defaults", "Declare at least one default_active: true; otherwise the resolver activates all capabilities.")

    # skill files: shape, duplicates, contradictions
    own_files = sorted((stack_dir / "skills").glob("*.yaml")) if (stack_dir / "skills").is_dir() else []
    seen_ids: Dict[str, str] = {}
    seen_titles: Dict[str, str] = {}
    purposes: List[Tuple[str, str]] = []
    definitions: List[str] = []
    referenced = set(all_refs)
    for path in own_files:
        rel = f"{own_prefix}skills/{path.name}"
        data = _load(path)
        if not data:
            rep.error("skill.parse", f"{rel} is empty or not a YAML object.")
            continue
        sid = str(data.get("id") or data.get("name") or "").strip()
        title = str(data.get("title") or data.get("name") or sid).strip()
        if not sid:
            rep.error("skill.shape", f"{rel} needs an `id` (or `name`).")
        elif sid != path.stem:
            rep.warn("skill.id", f"{rel}: id '{sid}' differs from the file name '{path.stem}'.")
        if str(data.get("status") or "").upper() == "TEMPLATE":
            rep.error("skill.status", f"{rel} is still marked TEMPLATE.")
        if require_protocol:
            if not data.get("id") and not data.get("name"):
                rep.error("skill.shape", f"{rel} needs a text `id` (or `name`).")
            for key in ("purpose", "status"):
                if not isinstance(data.get(key), str) or not data[key].strip():
                    rep.error("skill.shape", f"{rel} needs an explicit text {key}.")
            if str(data.get("status") or "").upper() != "ACTIVE" or not data.get("version"):
                rep.error("skill.status", f"{rel} needs a version and ACTIVE status.")
        if sid in core_ids or path.stem in core_ids:
            rep.error("core.duplicate", f"{rel} duplicates the core skill '{sid or path.stem}'.")
        if title.lower() in core_titles:
            rep.error("core.duplicate", f"{rel} has the same title as a core skill ('{title}').")
        if sid and sid in seen_ids:
            rep.error("skill.duplicate", f"Skill id '{sid}' is defined in {seen_ids[sid]} and {rel}.")
        seen_ids.setdefault(sid, rel)
        if title and title.lower() in seen_titles and seen_ids.get(sid) == rel:
            rep.error("skill.duplicate", f"Skills {seen_titles[title.lower()]} and {rel} share the title '{title}'.")
        seen_titles.setdefault(title.lower(), rel)
        purpose = " ".join(str(data.get("purpose") or "").split())
        for other_rel, other in purposes:
            if _similar(purpose, other) >= 0.85:
                rep.warn("skill.overlap", f"{rel} and {other_rel} have almost the same purpose.")
        for core_rel, info in core.items():
            if _similar(purpose, info["purpose"]) >= 0.85:
                rep.warn("core.overlap", f"{rel} overlaps the purpose of core skill {core_rel}.")
        purposes.append((rel, purpose))
        if isinstance(data.get("target_stack_definition") or data.get("stack_definition"), dict):
            definitions.append(rel)
            if rel not in refs["specific"]:
                rep.error("definition.unreachable", "The definition skill must be in skills.specific, independent of capabilities.")
            definition = data.get("target_stack_definition") or data.get("stack_definition")
            raw_validators = definition.get("validators")
            if not isinstance(raw_validators, list) or not raw_validators or any(not isinstance(v, dict) for v in raw_validators):
                rep.error("validators.shape", f"{rel} needs a non-empty list of validator objects.")
        checklist = data.get("checklist")
        if not isinstance(checklist, dict) or not isinstance(checklist.get("when"), str) or not checklist["when"].strip():
            rep.error("checklist.shape", f"{rel} needs checklist.when and role-specific actionable items.")
        else:
            for agent, items in checklist.items():
                if agent in ("when", "profiles", "by_profile"):
                    continue
                if agent not in STACK_AGENTS or not isinstance(items, list) or any(not isinstance(i, str) or not i.strip() for i in items):
                    rep.error("checklist.shape", f"{rel}: unsupported role or invalid checklist items for '{agent}'.")
        text = path.read_text(encoding="utf-8")
        found = PLACEHOLDER_RE.search(CORE_TOKEN_RE.sub("", text))
        if found:
            rep.error("skill.placeholder", f"{rel} contains placeholder text '{found.group()}' (TODO/TBD/{{{{ }}}}); "
                                           "only core tokens such as {{ target_architecture_mode }} are allowed.")
        for message in _contradictions(text):
            rep.error("core.contradiction", f"{rel} {message}.")
        if rel not in referenced:
            (rep.error if require_protocol else rep.warn)("skill.orphan", f"{rel} is not referenced by the manifest or capabilities.")
    rep.ok(f"{len(own_files)} stack skill file(s) inspected")
    if len(definitions) != 1:
        rep.error("definition.count", f"Exactly one stack-definition skill is required (found {len(definitions)}).")
    _validate_pre_migration(root, manifest, own_prefix, agents, rep)
    for extra in sorted(p for p in stack_dir.rglob("*") if p.is_file()):
        rel_in = extra.relative_to(stack_dir).as_posix()
        if rel_in not in ("stack.manifest.yaml", "capabilities.yaml", MARKER, "README.md") and not re.fullmatch(
                r"(skills|recipes)/[^/]+\.yaml|[a-zA-Z0-9_-]+\.json", rel_in):
            if rel_in != "install.sh":
                rep.error("files.unexpected", f"Unsupported file in the stack package: {rel_in}")

    # Do not let the permissive runtime resolver reinterpret malformed package data.
    if rep.errors:
        return rep.result(stack_id)

    # definition / directives / validators / runtime compatibility
    stack = registry.resolve(stack_id)
    definition = stack.stack_definition()
    if require_protocol:
        if definition.get("workload") not in WORKLOADS:
            rep.error("definition.workload", "target_stack_definition.workload is missing or unsupported; use one of: "
                      + ", ".join(WORKLOADS) + ".")
        toolchain = definition.get("toolchain")
        for key in ("versions", "bootstrap", "testing"):
            if not isinstance(toolchain, dict) or not isinstance(toolchain.get(key), str) or not toolchain[key].strip():
                rep.error("definition.toolchain", f"target_stack_definition.toolchain.{key} is missing: add a short text "
                          + {"versions": "with pinned versions (e.g. 'Java 25, Spring Boot 4.0.1, Maven 3.9.11').",
                             "bootstrap": "with how a project is created (e.g. 'Maven archetype + Spring Initializr').",
                             "testing": "with the test stack (e.g. 'JUnit 5, Mockito, AssertJ').",
                             }[key])
        if isinstance(toolchain, dict) and re.search(r"\b(latest|newest|unknown)\b", str(toolchain.get("versions") or ""), re.I):
            rep.error("definition.toolchain", "Floating or unknown versions cannot establish a target baseline.")
        if stack.output_path != "output/generated":
            rep.error("definition.output_path", "Custom stacks use output/generated; physical storage belongs to deployment configuration.")
    else:
        rep.warn("definition.legacy", "Shipped reference uses the legacy metadata contract; static validity is not version/runtime certification.")
    defined = definition.get("stack") if isinstance(definition.get("stack"), dict) else {}
    if require_protocol:
        if any(not isinstance(defined.get(k), str) or not defined[k].strip() for k in ("id", "name", "status")):
            rep.error("definition.stack", "Custom definitions need explicit stack.id, name and status.")
        if str(defined.get("status") or "").upper() != "ACTIVE" or not defined.get("version"):
            rep.error("definition.stack", "Custom definitions need a version and ACTIVE stack status.")
    if defined and str(defined.get("id") or "") != stack_id:
        rep.error("definition.id", f"target_stack_definition.stack.id '{defined.get('id')}' != manifest id '{stack_id}'.")
    for key, label in (("name", "stack name"), ("language", "language id"), ("architecture", "architecture summary"),
                       ("output_path", "generation.output_path")):
        value = stack.name if key == "name" else stack.language if key == "language" else \
            stack.architecture_summary if key == "architecture" else stack.output_path
        if not str(value or "").strip():
            rep.error(f"definition.{key}", f"The stack definition has no {label}.")
    output_path = stack.output_path or ""
    if output_path and (os.path.isabs(output_path) or ".." in Path(output_path).parts or not output_path.startswith("output/")):
        rep.error("definition.output_path", f"generation.output_path '{output_path}' must be relative and under output/.")
    validators = stack.validators()
    if not validators:
        rep.error("validators.missing", "The stack must declare at least one validator command.")
    vids: set = set()
    for v in validators:
        for code, message in _validator_errors(v):
            rep.error(code, message)
        vid = str(v.get("id") or "").strip()
        if not vid or not str(v.get("command") or v.get("definition") or "").strip():
            rep.error("validators.shape", f"Validator '{vid or '?'}' needs id and command.")
        if vid in vids:
            rep.error("validators.duplicate", f"Validator id '{vid}' is declared twice.")
        vids.add(vid)
        wd = str(v.get("working_dir") or "")
        if wd and (os.path.isabs(wd) or ".." in Path(wd).parts):
            rep.error("validators.working_dir", f"Validator '{vid}' working_dir '{wd}' must be relative.")
    for agent in STACK_AGENTS:
        directive = stack.agent_directives(agent)
        if not isinstance(directive, str) or not directive.strip():
            rep.error("directive.missing", f"Missing agent directive for '{agent}'.")
        elif PLACEHOLDER_RE.search(directive):
            rep.error("directive.placeholder", f"The '{agent}' directive contains placeholder text.")
        else:
            for message in _contradictions(directive):
                rep.error("core.contradiction", f"The '{agent}' directive {message}.")
        if not stack.definition_checklist(agent):
            rep.error("checklist.missing", f"The stack definition has no effective checklist for '{agent}'.")
    if expected_spec:
        if manifest.get("pre_migration"):
            rep.error("spec.capabilities", "Generation cannot add pre-migration actions to the accepted specification.")
        if any(validator.keys() - {*VALIDATOR_FIELDS, "gate", "phase"}
               or validator.get("gate", "required") != "required" for validator in validators):
            rep.error("spec.capabilities", "Generation cannot add executable hooks, skip conditions or unapproved validator options.")
        if stack.language != expected_spec["language"]:
            rep.error("spec.language", "Generated language differs from the accepted specification.")
        if stack.output_path != expected_spec["output_path"]:
            rep.error("spec.output_path", "Generated output root differs from the accepted specification.")
        if definition.get("workload") != expected_spec["workload"]:
            rep.error("spec.workload", "Generated workload differs from the accepted specification.")
        actual = [{k: v.get(k, "") for k in VALIDATOR_FIELDS} for v in validators]
        if actual != expected_spec["validators"]:
            rep.error("spec.validators", "Generated validator ids, commands, kinds or working directories differ from the specification.")
        toolchain = definition.get("toolchain") or {}
        toolchain = toolchain if isinstance(toolchain, dict) else {}
        for key, field in (("versions", "frameworks"), ("bootstrap", "build_tooling"), ("testing", "test_strategy")):
            if toolchain.get(key) != expected_spec[field]:
                rep.error("spec.toolchain", f"Generated toolchain.{key} must preserve the accepted {field} decision verbatim.")
    try:
        values = stack.template_values()
        empty = [k for k in ("target_stack", "target_stack_name", "target_stack_language", "target_stack_architecture",
                             "target_stack_output_path", "target_stack_validators", "target_stack_skills_catalog")
                 if not str(values.get(k) or "").strip()]
        if empty:
            rep.error("template.values", f"Recipe tokens would be empty: {', '.join(empty)}.")
        else:
            rep.ok("recipe tokens resolve")
    except BEST_EFFORT as exc:  # noqa: BLE001
        rep.error("template.values", f"Resolving the stack for the agents failed: {exc}")
    resolved_skills = dict.fromkeys(stack.skills() + [rel for agent in STACK_AGENTS for rel in stack.mandatory_skills(agent)])
    for rel in resolved_skills:
        if not (root / rel).is_file():
            rep.error("skills.unresolved", f"Resolved skill does not exist: {rel}")

    # shared project check (same rules `make check` applies to the active stack)
    try:
        from check_project import Checker

        checker = Checker(root, skip_tests=True)
        checker.check_project_target_stack({"target_stack": {"active": stack_id}})
        known = {e["message"] for e in rep.errors}
        for res in checker.results:
            if res.status == "FAIL":
                message = f"{res.name}: {res.detail}".strip(": ")
                if message not in known and not any(res.detail and res.detail in m for m in known):
                    rep.error("project.check", message)
        rep.ok("project check rules")
    except BEST_EFFORT as exc:  # noqa: BLE001
        rep.error("project.check", f"Shared project checks could not run: {exc}")
    return rep.result(stack_id)


# ── registration ──────────────────────────────────────────────────────────────

def register_stack(
    root: Path, staged_dir: Path, stack_id: str, *, dirname: str = "", origin: str = "stack-builder",
    source: str = "",
) -> Path:
    """Atomically publish a validated staged directory. Raises when the target exists."""
    dirname = dirname or stack_dir_name(stack_id)
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,60}", dirname):
        raise ValueError("Invalid stack directory name.")
    target = root / STACKS_REL / dirname
    # The temporary copy and destination must share a filesystem (catalog is a PVC/bind mount).
    tmp_parent = root / STACKS_REL / ".stack-builder-tmp"
    tmp_parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_parent / f"{dirname}-{uuid.uuid4().hex[:6]}"
    try:
        shutil.copytree(staged_dir, tmp)
        (tmp / MARKER).write_text(json.dumps({"stack_id": stack_id, "origin": origin, "source": source,
                                            "created_at": _now()}, indent=2) + "\n", encoding="utf-8")
        if target.exists() or stack_id in existing_stacks(root):
            raise FileExistsError(f"Stack '{stack_id}' already exists.")
        os.rename(tmp, target)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            tmp_parent.rmdir()
        except OSError:
            pass
    return target


# ── catalog (list / sync at startup / delete) ─────────────────────────────────

def builtin_dirs(root: Path) -> set:
    """Directory names shipped with the product (never deletable)."""
    names = {Path(rel).parent.name for rel in _DEFAULT_MANIFEST_BY_ID.values()}
    seed = os.getenv(BUILTIN_ENV, "").strip()
    if seed and Path(seed).is_dir():
        names |= {p.name for p in Path(seed).iterdir() if p.is_dir()}
    return names


def active_stack(root: Path) -> str:
    return TargetStackRegistry(root).active_id()


def list_stacks(root: Path, validate: bool = True) -> List[Dict[str, Any]]:
    """Every discovered stack with provenance, validity and whether it is the active one."""
    active = active_stack(root)
    builtin = builtin_dirs(root)
    out: List[Dict[str, Any]] = []
    registry = TargetStackRegistry(root)
    for sid, manifest in registry._discovered_manifests().items():  # noqa: SLF001
        dirname = manifest.parent.name
        is_builtin = dirname in builtin
        entry: Dict[str, Any] = {"id": sid, "dir": f"{STACKS_REL}/{dirname}", "builtin": is_builtin,
                                 "generated": (manifest.parent / MARKER).exists(), "active": sid == active,
                                 "deletable": not is_builtin, "valid": True, "errors": [], "warnings": [],
                                 "validation_level": "not_checked", "runtime_verified": False}
        try:
            marker = json.loads((manifest.parent / MARKER).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = {}
        entry["origin"] = "builtin" if is_builtin else marker.get("origin", "external") if isinstance(marker, dict) else "external"
        try:
            entry["name"] = registry.resolve(sid).name or sid
        except BEST_EFFORT:  # noqa: BLE001
            entry["name"] = sid
        if validate:
            result = validate_stack(root, sid)
            entry["valid"] = bool(result.get("valid"))
            entry["errors"] = [f"{e['code']}: {e['message']}" for e in result.get("errors", [])][:10]
            entry["warnings"] = result["warnings"]
            entry["validation_level"] = result["validation_level"]
        out.append(entry)
    return out


def sync_stacks(root: Path, log: Optional[LogFn] = None) -> Dict[str, Any]:
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError("Another stack operation is running.")
    try:
        return _sync_stacks(root, log)
    finally:
        _LOCK.release()


def _sync_stacks(root: Path, log: Optional[LogFn] = None) -> Dict[str, Any]:
    """Startup/refresh hook: seed shipped stacks missing from the mounted directory, then
    discover and validate what is there so the orchestrator is ready to run with it."""
    say = log or (lambda _m: None)
    seeded: List[str] = []
    seed = os.getenv(BUILTIN_ENV, "").strip()
    target_root = root / STACKS_REL
    if seed and Path(seed).is_dir():
        target_root.mkdir(parents=True, exist_ok=True)
        for src in sorted(Path(seed).iterdir()):
            if src.is_dir() and not (target_root / src.name).exists():
                shutil.copytree(src, target_root / src.name)
                seeded.append(src.name)
                say(f"stack seeded: {src.name}")
    from stack_builder_packages import restore_directories

    restored = restore_directories(root)
    for error in restored["source_errors"]:
        say(f"stack source '{error['stack_id']}': {error['error']}")
    stacks = list_stacks(root)
    active = active_stack(root)
    ids = [s["id"] for s in stacks]
    invalid = [s["id"] for s in stacks if not s["valid"]]
    for sid in invalid:
        say(f"stack '{sid}' is invalid and cannot be activated")
    report = {"stacks": stacks, "seeded": seeded, "invalid": invalid, "active": active,
              "active_missing": bool(active) and active not in ids, **restored}
    if report["active_missing"]:
        say(f"active stack '{active}' was not found in {STACKS_REL}")
    return report


def delete_stack(root: Path, stack_id: str) -> Dict[str, Any]:
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError("Another stack operation is running.")
    try:
        return _delete_stack(root, stack_id)
    finally:
        _LOCK.release()


def _delete_stack(root: Path, stack_id: str) -> Dict[str, Any]:
    """Remove a non-shipped stack and every orchestration-level trace of it."""
    manifests = TargetStackRegistry(root)._discovered_manifests()  # noqa: SLF001
    manifest = manifests.get(stack_id)
    if manifest is None:
        raise KeyError(f"Stack '{stack_id}' does not exist.")
    stack_dir = manifest.parent
    if stack_dir.name in builtin_dirs(root):
        raise PermissionError(f"Stack '{stack_id}' ships with the product and cannot be deleted.")
    from stack_builder_packages import forget_directory

    forget_directory(root, stack_id)
    shutil.rmtree(stack_dir)
    deselected = False
    if active_stack(root) == stack_id:
        config_store.set_settings(root, "project", {"target_stack.active": ""})
        deselected = True
    marked: List[str] = []
    base = builder_root(root)
    for result_path in sorted(base.glob("*/result.json")) if base.is_dir() else []:
        try:
            data = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("stack_id") == stack_id and data.get("status") == "registered":
            _write_json(result_path, {**data, "status": "removed", "removed_at": _now()})
            marked.append(result_path.parent.name)
    return {"removed": stack_id, "dir": f"{STACKS_REL}/{stack_dir.name}", "deselected": deselected, "runs_marked": marked}


# ── orchestration ─────────────────────────────────────────────────────────────

def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_result(root: Path, run_id: str = "") -> Dict[str, Any]:
    base = builder_root(root)
    if not run_id:
        latest = base / "latest.json"
        try:
            run_id = str(json.loads(latest.read_text(encoding="utf-8")).get("run_id") or "")
        except (OSError, ValueError):
            return {"status": "idle"}
    try:
        return json.loads((base / run_id / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "idle"}


def list_runs(root: Path) -> List[Dict[str, Any]]:
    runs: List[Dict[str, Any]] = []
    base = logs_root(root)
    for status in base.glob("*/status.json") if base.is_dir() else []:
        try:
            runs.append(json.loads(status.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(runs, key=lambda r: str(r.get("started_at", "")), reverse=True)


def logs_lines(root: Path, run_id: str = "", tail: int = 80) -> List[str]:
    if not run_id:
        run_id = str(read_result(root).get("run_id") or "")
    path = logs_root(root) / run_id / "launcher.log" if run_id else None
    if not path or not path.is_file():
        return []
    return path.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, tail):]


def build_stack(
    root: Path,
    raw_spec: Dict[str, Any],
    log: Optional[LogFn] = None,
    stop_event: Optional[threading.Event] = None,
    run_id: str = "",
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Run the whole pipeline. ``status``: needs_input | invalid | registered | failed | stopped.

    ``runner`` replaces the agent call (tests): ``runner(prompt, cwd, selection)`` -> StepResult.
    """
    from stack_builder_security import SecurityError, inspect

    try:
        inspect(raw_spec)
    except SecurityError as exc:
        return {"status": "invalid", "errors": [str(exc)], "security_code": exc.code}
    root = root.resolve()
    run_id = run_id or time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    run_dir = builder_root(root) / run_id
    log_dir = logs_root(root) / run_id
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "launcher.log"
    started = _now()
    result: Dict[str, Any] = {"run_id": run_id, "status": "running", "started_at": started, "finished_at": "",
                              "stack_id": "", "missing": [], "inferred": [], "validation": None, "errors": [],
                              "phase": "precheck"}

    def emit(text: str) -> None:
        if not text:
            return
        with log_file.open("a", encoding="utf-8") as handle:
            handle.write(text if text.endswith("\n") else text + "\n")
        if log:
            log(text)

    def save(status: Optional[str] = None) -> Dict[str, Any]:
        if status:
            result["status"] = status
            if status != "running":
                result["finished_at"] = _now()
        _write_json(run_dir / "result.json", result)
        _write_json(log_dir / "status.json", {"kind": "stack-builder", "run_id": run_id, "status": result["status"],
                                              "started_at": started, "finished_at": result["finished_at"],
                                              "stack_id": result["stack_id"]})
        _write_json(builder_root(root) / "latest.json", {"run_id": run_id})
        return result

    if not _LOCK.acquire(blocking=False):
        result["errors"] = ["Another stack build is already running."]
        return save("failed")
    try:
        spec = normalize_spec(raw_spec)
        result["stack_id"] = spec["id"]
        _write_json(run_dir / "spec.json", spec)
        save()
        missing = precheck(root, spec)
        if missing:
            result["missing"] = missing
            emit("[stack-builder] Specification is not sufficient: " + "; ".join(m["field"] for m in missing))
            return save("needs_input")

        selection = resolve_selection(root, agent_name="skill_creator")
        if runner is None and selection.errors:
            result["errors"] = list(selection.errors)
            return save("failed")
        emit(f"[stack-builder] Run {run_id} | stack={spec['id']} | runner={selection.runner} "
             f"provider={selection.provider} model={selection.resolved_model} (analyst selection)")

        workspace = run_dir / "workspace"
        staged = prepare_staging(root, workspace, spec["id"])
        assessment_rel = f"{ASSESSMENT_NAME}"
        prompt = render_prompt(root, spec, assessment_rel)
        before = snapshot(root)
        staging_before = snapshot(workspace)
        result["phase"] = "generating"
        save()
        if runner is not None:
            step = runner(prompt, workspace, selection)
        else:
            step = _generate_json(root, prompt, workspace, selection, spec["id"], stop_event)
        touched = restore_changes(root, before)
        allowed_prefix = f"{STACKS_REL}/{stack_dir_name(spec['id'])}/"
        staging_after = snapshot(workspace)
        staging_touched = [rel for rel in staging_before.keys() | staging_after.keys()
                           if not rel.startswith(allowed_prefix) and staging_before.get(rel) != staging_after.get(rel)]
        if staging_touched:
            result["errors"] = ["The agent changed read-only staging references: " + ", ".join(sorted(staging_touched)[:10])]
            return save("failed")
        if touched:
            result["errors"] = ["The agent wrote outside the staging workspace; the changes were reverted: "
                                + ", ".join(touched[:10])]
            emit("[stack-builder] " + result["errors"][0])
            return save("failed")
        if not step.ok:
            result["errors"] = list(step.errors)
            return save("stopped" if step.cancelled else "failed")

        assessment = _read_assessment(workspace)
        assessment_errors = _assessment_errors(assessment)
        if assessment_errors:
            result["errors"] = assessment_errors
            return save("failed")
        _write_json(run_dir / ASSESSMENT_NAME, assessment)
        result["inferred"] = assessment.get("inferred") or []
        if assessment.get("sufficient") is not True:
            result["missing"] = assessment.get("missing") or [
                {"field": "assessment", "why": "The agent did not confirm the specification is sufficient.",
                 "question": "Add more detail about the technology and try again."}]
            emit("[stack-builder] The agent needs more information; nothing was generated.")
            return save("needs_input")

        result["phase"] = "validating"
        save()
        report = validate_stack(workspace, spec["id"], runtime_root=root, expected_spec=spec)
        result["validation"] = report
        _write_json(run_dir / "report.json", report)
        if not report["valid"]:
            emit(f"[stack-builder] Validation failed with {len(report['errors'])} error(s); not registered.")
            return save("invalid")

        result["phase"] = "registering"
        save()
        if stop_event is not None and stop_event.is_set():
            return save("stopped")
        try:
            target = register_stack(root, staged, spec["id"])
        except (OSError, FileExistsError) as exc:
            result["errors"] = [f"Registration failed: {exc}"]
            return save("failed")
        final = validate_stack(root, spec["id"])
        if not final["valid"]:
            shutil.rmtree(target, ignore_errors=True)
            result["validation"] = final
            emit("[stack-builder] Post-registration validation failed; registration rolled back.")
            return save("invalid")
        result["registered_path"] = str(target.relative_to(root))
        emit(f"[stack-builder] Stack '{spec['id']}' registered at {result['registered_path']}.")
        shutil.rmtree(workspace, ignore_errors=True)
        return save("registered")
    except BEST_EFFORT as exc:  # noqa: BLE001 - always leave a readable result
        result["errors"] = [f"Unexpected error: {exc}"]
        emit(result["errors"][0])
        return save("failed")
    finally:
        _LOCK.release()


def _generate_json(root: Path, prompt: str, workspace: Path, selection: Any, stack_id: str,
                   stop_event: Optional[threading.Event]) -> StepResult:
    from stack_builder_model import json_response
    from stack_builder_packages import _check_files
    from stack_builder_security import SecurityError, inspect, package

    contract = (
        "\n\nSECURITY OUTPUT CONTRACT (overrides file-writing instructions above): "
        "You have NO tools. Do not read/write files, execute commands, fetch URLs, use MCP or delegate. "
        "Return only JSON {\"assessment\": <protocol v1 assessment>, \"files\": "
        "{\"stack.manifest.yaml\": \"YAML text\", \"capabilities.yaml\": \"YAML text\", "
        "\"skills/name.yaml\": \"YAML text\"}}. Files are relative to the new stack folder. "
        "No recipes, pre_migration, pre_command, install hooks or additional executable actions. "
        "Keep accepted validators exactly. If insufficient, return files:{} and actionable missing questions. "
        "The server alone validates and writes approved files."
    )
    try:
        response = json_response(root, prompt + contract, selection, stop_event)
        assessment = response.get("assessment")
        if not isinstance(assessment, dict):
            raise SecurityError("security.model_json", "The model did not return an assessment object.")
        inspect(assessment)
        errors = _assessment_errors(assessment)
        if errors:
            return StepResult(False, errors)
        raw_files = response.get("files")
        if not isinstance(raw_files, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in raw_files.items()):
            raise SecurityError("security.model_json", "The model did not return text package files.")
        if assessment["sufficient"]:
            prefix = f"{STACKS_REL}/{stack_dir_name(stack_id)}/"
            files = {name.removeprefix(prefix): value.encode("utf-8") for name, value in raw_files.items()}
            if len(files) != len(raw_files):
                raise SecurityError("security.duplicate", "Duplicate model package paths.")
            _check_files(files)
            package(files)
            target = workspace / STACKS_REL / stack_dir_name(stack_id)
            for name, content in files.items():
                path = target / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
        _write_json(workspace / ASSESSMENT_NAME, assessment)
        return StepResult(True)
    except InterruptedError:
        return StepResult(False, ["Generation stopped."], cancelled=True)
    except (SecurityError, ValueError, UnicodeError) as exc:
        return StepResult(False, [str(exc)])


def _read_assessment(workspace: Path) -> Dict[str, Any]:
    try:
        data = json.loads((workspace / ASSESSMENT_NAME).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _assessment_errors(data: Dict[str, Any]) -> List[str]:
    if (type(data.get("protocol_version")) is not int or data["protocol_version"] != 1 or not isinstance(data.get("sufficient"), bool)
            or not isinstance(data.get("missing"), list) or not isinstance(data.get("inferred"), list)
            or not isinstance(data.get("core_overlap"), list)):
        return ["The agent assessment does not satisfy Create Skill protocol v1."]
    if any(not isinstance(item, str) or not item.strip() for item in data["core_overlap"]):
        return ["Assessment core_overlap entries must identify core skills as text."]
    for entry in data["missing"]:
        if not isinstance(entry, dict) or any(not isinstance(entry.get(k), str) or not entry[k].strip() for k in ("field", "why", "question")):
            return ["Assessment missing decisions need field, why and question."]
    for entry in data["inferred"]:
        if (not isinstance(entry, dict) or entry.get("basis") not in {"user-provided", "unambiguous-convention", "tool-default"}
                or any(not isinstance(entry.get(k), str) or not entry[k].strip() for k in ("decision", "detail"))):
            return ["Assessment inferred decisions need documented, allowed provenance."]
    compatibility = data.get("compatibility")
    if (not isinstance(compatibility, dict) or compatibility.get("status") not in {"compatible", "needs_review", "unsupported"}
            or not isinstance(compatibility.get("evidence"), list) or not compatibility["evidence"]
            or any(not isinstance(v, str) or not v.strip() for v in compatibility["evidence"])
            or not isinstance(compatibility.get("risks"), list)
            or any(not isinstance(v, str) or not v.strip() for v in compatibility["risks"])):
        return ["Assessment compatibility needs status, concrete evidence and an explicit risks list."]
    if data["sufficient"] and (data["missing"] or compatibility["status"] != "compatible" or compatibility["risks"]):
        return ["Assessment claims sufficiency with unresolved decisions, compatibility or risks."]
    if not data["sufficient"] and not data["missing"]:
        return ["An insufficient assessment must name actionable missing decisions."]
    return []


def spec_schema() -> Dict[str, Any]:
    """Form definition served to the UI (single source of truth for the fields)."""
    return {"fields": SPEC_FIELDS, "validator_fields": list(VALIDATOR_FIELDS), "protocol_version": 1,
            "validation_level": "static", "runtime_verified": False}
