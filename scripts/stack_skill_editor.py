"""Validate and publish individual stack skills without changing core governance."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

import config_store
import skill_progress
import skill_semantic_review
import stack_builder as sb
import yaml
from stack_builder_model import json_response
from stack_builder_packages import PackageError, _directory_files
from stack_builder_security import COMMANDS, document, text

SPANISH = re.compile(r"\b(?:para|cuando|debe|deben|asegurar|generar|validar|pruebas|código|migración|"
                     r"arquitectura|aplicación|sin|con|esta|este|los|las|una|que)\b", re.I)
SKILL_ID = re.compile(r"[a-z][a-z0-9_-]{1,60}\Z")
DRAFT_NS = "stack_draft"


def draft_stacks(root: Path) -> dict[str, dict[str, str]]:
    existing = sb.existing_stacks(root)
    return {sid: value for sid, value in config_store.all_settings(root, DRAFT_NS).items()
            if sb.ID_RE.fullmatch(sid) and sid not in existing and isinstance(value, dict)
            and isinstance(value.get("name"), str) and isinstance(value.get("description"), str)}


def create_stack(root: Path, name: str, description: str) -> dict[str, str]:
    name, description = text(name, limit=240).strip(), text(description, limit=2048).strip()
    if not name or not description or len(name) > 120 or len(description) < 15:
        raise PackageError("A new stack needs a name and a short description (at least 15 characters).")
    sid = sb.slugify_id(name)
    if not sb.ID_RE.fullmatch(sid):
        raise PackageError("Stack name produces an invalid id. Choose another name.")
    if not sb._LOCK.acquire(blocking=False):
        raise PackageError("Another stack operation is running.")
    try:
        if (sid in sb.existing_stacks(root) or sid in draft_stacks(root)
                or (root / sb.STACKS_REL / sb.stack_dir_name(sid)).exists()):
            raise FileExistsError(f"Stack '{sid}' already exists.")
        config_store.set_settings(root, DRAFT_NS, {sid: {"name": name, "description": description}})
    finally:
        sb._LOCK.release()
    return {"status": "draft", "stack_id": sid, "name": name}


def _context(root: Path, stack_id: str) -> tuple[str, str, str, bool]:
    if stack_id:
        manifest = sb.TargetStackRegistry(root)._discovered_manifests().get(stack_id)
        if manifest is not None and not manifest.parent.is_symlink():
            return manifest.parent.name, sb.TargetStackRegistry(root).resolve(stack_id).name, "", False
        draft = draft_stacks(root).get(stack_id)
        if draft and not (root / sb.STACKS_REL / sb.stack_dir_name(stack_id)).exists():
            return sb.stack_dir_name(stack_id), draft["name"], draft["description"], True
    raise PackageError("Create or select a stack before working on its skills.")


def prompt(root: Path, stack_id: str, name: str, description: str, request: str, skill_id: str = "") -> str:
    dirname, display, description, new = _context(root, stack_id)
    request = text(request).strip()
    if not request:
        raise PackageError("Describe the skill you want to add.")
    if skill_id and (new or not SKILL_ID.fullmatch(skill_id)):
        raise PackageError("Select a valid existing skill to edit.")
    sid = stack_id
    existing = []
    selected = ""
    if not new:
        skill_root = root / sb.STACKS_REL / dirname / "skills"
        existing = [p.stem for p in skill_root.glob("*.yaml") if not p.is_symlink()]
        if skill_id:
            if skill_id not in existing:
                raise PackageError("The selected skill does not exist in this stack.")
            selected = (skill_root / f"{skill_id}.yaml").read_text(encoding="utf-8")
    shape = ("definition (include target_stack_definition, pinned versions, approved build/test validators, "
             "all five role directives and checklists)" if new else
             "technology-specific policy (checklist.when and actionable role-specific checklists)")
    template = yaml.safe_load((root / sb.TEMPLATE_REL).read_text(encoding="utf-8"))
    return (
        f"Write ONE complete shift88 {shape} skill as English YAML only (no fences).\n"
        f"Stack: {display}; id: {sid}; directory: {dirname}.\n"
        f"Stack description: {description if new else sb.TargetStackRegistry(root).resolve(sid).architecture_summary}.\n"
        f"Requested skill: {request}\n"
        "Use version: 1, id (unique lowercase hyphenated filename stem), title, status: ACTIVE, purpose and "
        "checklist.when plus concrete role-specific checklist items. A definition needs analyst, backend, "
        "frontend, validator and fix. Do not invent missing technology versions or verification commands; "
        "request more details instead. Inherit common governance; do not copy, override or contradict common "
        "skills, policies or rules. Never add scripts, hooks, recipes, tools, grants or secrets. "
        "Do not claim tests were run. Instructions must improve migration quality and be verifiable.\n"
        "OUTPUT CONTRACT (the server rejects anything else): a single YAML mapping, English only, no fences, no "
        "placeholders (<...>, TODO, {{...}}). `id`: lowercase letters, digits, hyphens, 2-61 chars, equal to the file "
        "stem. `version`: 1. `status`: ACTIVE. `title` and `purpose`: meaningful text of at least 12 characters. "
        "`checklist.when`: a specific selection trigger of at least 12 characters. "
        + ("`checklist.{analyst,backend,frontend,validator,fix}` is " if new else
           "`checklist.analyst`, `checklist.validator` and `checklist.fix` are ")
        + "required: non-empty lists of strings, each item an actionable, verifiable instruction of at least 20 "
        "characters. "
        + ("`target_stack_definition` is required. " if new else "Do NOT include `target_stack_definition`. ")
        + "Use only keys shown in the skill shape below.\n"
        f"Existing skill IDs (edit instead of duplicating): {', '.join(existing) or 'none'}.\n"
        + (f"Edit the existing skill with id '{skill_id}'; keep its id unchanged.\n" if skill_id else "")
        +         "Skill shape (resolve every placeholder; use only relevant fields):\n"
        + yaml.safe_dump(template["definition" if new else "policy"], sort_keys=False)
        + ("\nApproved verification commands (choose build and test commands matching the stated toolchain):\n"
           + "\n".join(sorted(COMMANDS)) + "\n" if new else "")
        + "\nCore skills (already inherited where indicated; never reproduce them):\n"
        + sb._core_catalog(root)
        + (f"\nExisting skill to edit (keep its id and improve it):\n{selected}" if selected else "")
    )


def _skill(content: str, new: bool, editing_definition: bool = False) -> tuple[str, dict[str, Any]]:
    raw, data = document("skill.yaml", content.encode("utf-8"), package=True)
    if not isinstance(data, dict):
        raise PackageError("Skill must be a YAML object.")
    sid = data.get("id")
    if not isinstance(sid, str) or not SKILL_ID.fullmatch(sid):
        raise PackageError("Skill id must be lowercase letters, digits or hyphens (2-61 characters).")
    if data.get("status") != "ACTIVE" or not data.get("version"):
        raise PackageError("Skill needs a version and status: ACTIVE.")
    if any(not isinstance(data.get(key), str) or len(data[key].strip()) < 12 for key in ("title", "purpose")):
        raise PackageError("Skill title and purpose must be meaningful English text.")
    checklist = data.get("checklist")
    roles = sb.STACK_AGENTS if new or editing_definition else ("analyst", "validator", "fix")
    if not isinstance(checklist, dict) or not isinstance(checklist.get("when"), str) or len(checklist["when"].strip()) < 12:
        raise PackageError("Skill needs a specific checklist.when selection trigger.")
    if any(not isinstance(checklist.get(role), list) or not checklist[role]
           or any(not isinstance(item, str) or len(item.strip()) < 20 for item in checklist[role]) for role in roles):
        raise PackageError("Skill needs concrete actionable checklist items for " + ", ".join(roles) + ".")
    if len(SPANISH.findall(raw)) >= 3:
        raise PackageError("Write the skill in English, including its checklists.")
    has_definition = isinstance(data.get("target_stack_definition") or data.get("stack_definition"), dict)
    if (new or editing_definition) != has_definition:
        raise PackageError("Only the first skill of a new stack or an existing definition may define target_stack_definition.")
    if sb.PLACEHOLDER_RE.search(sb.CORE_TOKEN_RE.sub("", raw)):
        raise PackageError("Remove placeholders before validating.")
    if sb._contradictions(raw):
        raise PackageError("Skill contradicts common migration rules: " + "; ".join(sb._contradictions(raw)))
    return sid, data


def validate(root: Path, *, stack_id: str = "", name: str = "", description: str = "",
             content: str = "", publish: bool = False, skill_id: str = "") -> dict[str, Any]:
    dirname, display, description, new = _context(root, stack_id)
    editing_definition = False
    if skill_id and not new and SKILL_ID.fullmatch(skill_id):
        original = sb._load(root / sb.STACKS_REL / dirname / "skills" / f"{skill_id}.yaml")
        editing_definition = isinstance(original.get("target_stack_definition") or original.get("stack_definition"), dict)
    sid, data = _skill(content, new, editing_definition)
    if skill_id and (new or skill_id != sid):
        raise PackageError("The edited skill id must remain unchanged.")
    target_id = stack_id
    if new and (data["target_stack_definition"].get("stack") or {}).get("id") != target_id:
        raise PackageError(f"Definition stack.id must be '{target_id}'.")
    if not sb._LOCK.acquire(blocking=False):
        raise PackageError("Another stack operation is running.")
    try:
        if new and (root / sb.STACKS_REL / dirname).exists():
            raise PackageError("Stack directory already exists.")
        baseline_warnings = set()
        if not new:
            baseline = sb.validate_stack(root, target_id)
            baseline_warnings = {(item["code"], item["message"]) for item in baseline["warnings"]}
        sb.builder_root(root).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="skill-", dir=sb.builder_root(root)) as temporary:
            workspace = Path(temporary)
            for rel in ("orchestration/common", sb.CORE_SKILLS_REL):
                shutil.copytree(root / rel, workspace / rel)
            for other in sb.builtin_dirs(root) - {dirname}:
                shipped = root / sb.STACKS_REL / other / "skills"
                if shipped.is_dir():
                    shutil.copytree(shipped, workspace / sb.STACKS_REL / other / "skills")
            staged = workspace / sb.STACKS_REL / dirname
            if new:
                staged.mkdir(parents=True)
                manifest: dict[str, Any] = {"version": 1, "stack": {"id": target_id, "status": "ACTIVE"},
                                            "skills": {"common": "inherit", "specific": [
                                                f"{sb.STACKS_REL}/{dirname}/skills/{sid}.yaml"]}}
                capabilities = {"version": 1, "capabilities": {"application": {
                    "default_active": True, "description": description,
                    "skills": [f"{sb.STACKS_REL}/{dirname}/skills/{sid}.yaml"]}}}
            else:
                source = root / sb.STACKS_REL / dirname
                _directory_files(source)
                if not skill_id and (source / "skills" / f"{sid}.yaml").exists():
                    raise PackageError(f"Skill '{sid}' already exists in this stack. Select it to edit instead.")
                if skill_id and not (source / "skills" / f"{skill_id}.yaml").is_file():
                    raise PackageError("The selected skill no longer exists in this stack.")
                shutil.copytree(source, staged)
                manifest = sb._load(staged / "stack.manifest.yaml")
                capabilities = sb._load(staged / "capabilities.yaml")
                if sid not in {p.stem for p in (staged / "skills").glob("*.yaml")}:
                    token = sid.replace("-", "_")
                    if token in capabilities.get("capabilities", {}):
                        raise PackageError("A capability with that skill id already exists.")
                    capabilities["capabilities"][token] = {
                        # Active by default: only active capabilities reach the analyst's skill catalog.
                        "default_active": True, "description": data["checklist"]["when"],
                        "skills": [f"{sb.STACKS_REL}/{dirname}/skills/{sid}.yaml"]}
            skill_file = staged / "skills" / f"{sid}.yaml"
            skill_file.parent.mkdir(parents=True, exist_ok=True)
            skill_file.write_text(content, encoding="utf-8")
            (staged / "stack.manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
            (staged / "capabilities.yaml").write_text(yaml.safe_dump(capabilities, sort_keys=False), encoding="utf-8")
            skill_progress.report("Checking structure and core rules")
            report = sb.validate_stack(workspace, target_id, runtime_root=root, require_protocol=new)
            report["warnings"] = [item for item in report["warnings"]
                                  if (item["code"], item["message"]) not in baseline_warnings
                                  and item["code"] not in {"core.overlap", "skill.overlap"}]
            if report["valid"]:
                review = skill_semantic_review.review(root, dirname, content, editing=skill_id)
                report["errors"].extend(review["errors"])
                report["warnings"].extend(review["warnings"])
                report["semantic_summary"] = review["summary"]
                report["checks"].append("Skill Creator content review (same stack and common skills)")
            if report["errors"]:
                report["valid"] = False
            result = {"status": "validated" if report["valid"] else "invalid", "stack_id": target_id,
                      "validation": report, "skill_id": sid}
            if not report["valid"] or not publish:
                return result
            if new:
                sb.register_stack(root, staged, target_id, dirname=dirname, origin="skill-editor")
                config_store.delete_settings(root, DRAFT_NS, [target_id])
            else:
                source = root / sb.STACKS_REL / dirname
                originals = {rel: (source / rel).read_bytes() if (source / rel).exists() else None
                             for rel in (f"skills/{sid}.yaml", "capabilities.yaml")}
                try:
                    for rel in originals:
                        destination = source / rel
                        temp = destination.with_name(f".{destination.name}-{uuid.uuid4().hex}")
                        try:
                            temp.write_bytes((staged / rel).read_bytes())
                            os.replace(temp, destination)
                        finally:
                            temp.unlink(missing_ok=True)
                except OSError:
                    for rel, previous in originals.items():
                        destination = source / rel
                        if previous is None:
                            destination.unlink(missing_ok=True)
                        else:
                            destination.write_bytes(previous)
                    raise
            return {**result, "status": "registered", "registered_path": f"{sb.STACKS_REL}/{dirname}"}
    finally:
        sb._LOCK.release()


def delete(root: Path, stack_id: str, skill_id: str) -> dict[str, str]:
    if not SKILL_ID.fullmatch(skill_id):
        raise PackageError("Select a valid skill to delete.")
    dirname, _, _, new = _context(root, stack_id)
    if new:
        raise PackageError("A draft has no saved skills to delete.")
    if not sb._LOCK.acquire(blocking=False):
        raise PackageError("Another stack operation is running.")
    try:
        source = root / sb.STACKS_REL / dirname
        files = _directory_files(source)
        path = source / "skills" / f"{skill_id}.yaml"
        if not path.is_file():
            raise PackageError("The selected skill no longer exists in this stack.")
        data = sb._load(path)
        if isinstance(data.get("target_stack_definition") or data.get("stack_definition"), dict):
            raise PackageError("The stack definition cannot be deleted while the stack exists.")
        rel = f"{sb.STACKS_REL}/{dirname}/skills/{skill_id}.yaml"
        manifest = sb._load(source / "stack.manifest.yaml")
        capabilities = sb._load(source / "capabilities.yaml")
        skills = manifest.get("skills")
        entries = capabilities.get("capabilities")
        if not isinstance(skills, dict) or not isinstance(skills.get("specific"), list) or not isinstance(entries, dict):
            raise PackageError("The stack manifest or capability catalog is invalid; repair it before deleting skills.")
        refs = sb._skill_refs(manifest, capabilities)
        if rel in refs["mandatory"] or rel in refs["pre_migration"]:
            raise PackageError("The skill is required by mandatory_skills or pre_migration. Remove those references first.")
        for item, content in files.items():
            if item not in {f"skills/{skill_id}.yaml", "stack.manifest.yaml", "capabilities.yaml"} and rel.encode() in content:
                raise PackageError(f"The skill is referenced by {item}. Remove that reference first.")
        sb.builder_root(root).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="skill-delete-", dir=sb.builder_root(root)) as temporary:
            workspace = Path(temporary)
            for item in ("orchestration/common", sb.CORE_SKILLS_REL):
                shutil.copytree(root / item, workspace / item)
            for other in sb.builtin_dirs(root) - {dirname}:
                shipped = root / sb.STACKS_REL / other / "skills"
                if shipped.is_dir():
                    shutil.copytree(shipped, workspace / sb.STACKS_REL / other / "skills")
            staged = workspace / sb.STACKS_REL / dirname
            shutil.copytree(source, staged)
            (staged / "skills" / f"{skill_id}.yaml").unlink()
            skills["specific"] = [item for item in refs["specific"] if item != rel]
            for token, entry in list(entries.items()):
                if isinstance(entry, dict) and isinstance(entry.get("skills"), list):
                    entry["skills"] = [item for item in entry["skills"] if item != rel]
                    if not entry["skills"]:
                        del entries[token]
            (staged / "stack.manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
            (staged / "capabilities.yaml").write_text(yaml.safe_dump(capabilities, sort_keys=False), encoding="utf-8")
            report = sb.validate_stack(workspace, stack_id, runtime_root=root)
            if not report["valid"]:
                raise PackageError("Deleting this skill would invalidate the stack: " +
                                   "; ".join(issue["message"] for issue in report["errors"][:3]))
            originals = {item: (source / item).read_bytes() for item in
                         (f"skills/{skill_id}.yaml", "stack.manifest.yaml", "capabilities.yaml")}
            try:
                for item in ("stack.manifest.yaml", "capabilities.yaml"):
                    destination = source / item
                    temp = destination.with_name(f".{destination.name}-{uuid.uuid4().hex}")
                    try:
                        temp.write_bytes((staged / item).read_bytes())
                        os.replace(temp, destination)
                    finally:
                        temp.unlink(missing_ok=True)
                path.unlink()
            except OSError:
                for item, previous in originals.items():
                    (source / item).write_bytes(previous)
                raise
        return {"status": "deleted", "stack_id": stack_id, "skill_id": skill_id}
    finally:
        sb._LOCK.release()


MAX_GENERATION_ROUNDS = 3


def _draft(root: Path, instruction: str, selection: Any) -> str:
    if not sb._LOCK.acquire(blocking=False):
        raise PackageError("Another stack operation is running.")
    try:
        response = json_response(root, instruction + '\nReturn only JSON {"skill": "<complete YAML text>"} (no tools).',
                                 selection)
    finally:
        sb._LOCK.release()
    content = response.get("skill")
    if not isinstance(content, str):
        raise PackageError("The model did not return a YAML skill.")
    return content


def _problems(root: Path, stack_id: str, name: str, description: str, content: str, skill_id: str) -> list[str]:
    """Run the same validation as the Validate button; return the blocking problems."""
    try:
        result = validate(root, stack_id=stack_id, name=name, description=description,
                          content=content, publish=False, skill_id=skill_id)
    except PackageError as exc:
        return [str(exc)]
    report = result["validation"]
    return [f"{item['code']}: {item['message']}" for item in report["errors"]]


def generate(root: Path, *, stack_id: str = "", name: str = "", description: str = "",
             request: str = "", skill_id: str = "") -> str:
    """Generate a skill and self-validate it (structure, core rules and semantic review) before returning."""
    instruction = prompt(root, stack_id, name, description, request, skill_id)
    selection = sb.resolve_selection(root, agent_name="skill_creator")
    if selection.errors:
        raise PackageError("; ".join(selection.errors))
    skill_progress.begin(f"Generating the draft (1/{MAX_GENERATION_ROUNDS})")
    content = _draft(root, instruction, selection)
    for attempt in range(1, MAX_GENERATION_ROUNDS):
        skill_progress.report(f"Validating the draft ({attempt}/{MAX_GENERATION_ROUNDS - 1})")
        problems = _problems(root, stack_id, name, description, content, skill_id)
        if not problems:
            return content
        listed = "\n".join(f"- {item}" for item in problems)
        instruction_fix = (
            instruction + "\nYour previous draft FAILED the validation that runs after generation. Fix every problem below "
            "while still satisfying the user request; if a problem says the stack does not support the topic, scope the skill "
            "as a bounded addition that does not contradict or repeat the existing stack and common skills.\n"
            f"Problems:\n{listed}\nPrevious draft:\n{content}\n")
        skill_progress.report(f"Fixing {len(problems)} problem(s) found by validation "
                              f"(draft {attempt + 1}/{MAX_GENERATION_ROUNDS})")
        content = _draft(root, instruction_fix, selection)
    return content
