"""Target Stack Registry.

Central, declarative resolution of the migration TARGET stack. The core never
hardcodes a stack id; it resolves the active stack from
``project.config.json -> target_stack.active`` and discovers stack manifests
under ``orchestration/target-stacks``. The selected stack then loads its own
manifest, capabilities file and skills.

Adding a new stack requires NO core change:

  1. Create ``orchestration/target-stacks/<id>/stack.manifest.yaml``.
  2. Add skills under ``orchestration/target-stacks/<id>/skills/``.
  3. Declare capability tokens in ``orchestration/target-stacks/<id>/capabilities.yaml``.

The project config persists only the selected stack id. Legacy
``target_stack.supported_stacks`` descriptors are tolerated as a fallback, but
new configuration must not duplicate language, output paths, architecture,
validators, libraries or capability selections outside target-stack files.

The registry exposes ``template_values()`` which returns plain strings injected
into agent recipe prompts via the existing ``{{ token }}`` substitution. This is
the single seam where per-stack knowledge reaches the agents.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import config_store
from error_groups import BEST_EFFORT

try:
    import yaml
except ImportError:  # pragma: no cover - yaml is a hard dep of the engine
    yaml = None  # type: ignore

COMMON_MANIFEST_REL = "orchestration/common/common.manifest.yaml"

# Fallback manifest path for stacks whose directory name differs from the stack id.
# Only needed when the id ≠ directory name; all other stacks are resolved by convention.
_DEFAULT_MANIFEST_BY_ID = {
    "java_react": "orchestration/target-stacks/java-spring/stack.manifest.yaml",
}

# Keys the registry always provides so no `{{ token }}` is ever left dangling.
_TEMPLATE_KEYS = (
    "target_stack",
    "target_stack_name",
    "target_stack_language",
    "target_stack_platforms",
    "target_stack_deployment",
    "target_stack_capabilities",
    "target_stack_architecture",
    "target_stack_skills_catalog",
    "target_stack_analyst_directives",
    "target_stack_backend_directives",
    "target_stack_frontend_directives",
    "target_stack_validator_directives",
    "target_stack_fix_directives",
    "target_stack_output_path",
    "target_stack_validators",
    "target_architecture_mode",
    "target_architecture_selected",
    "target_architecture_decision",
    "target_stack_precedence",
)


def _load_yaml(path: Path) -> Dict[str, Any]:
    if yaml is None:
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, Exception):  # noqa: BLE001 - never let config parsing crash a run
        return {}
    return data if isinstance(data, dict) else {}


def _deep_merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    """Merge nested dictionaries, with overlay values taking precedence."""
    result = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


class TargetStack:
    """Resolved view of a single target stack (manifest + project descriptor)."""

    def __init__(
        self,
        stack_id: str,
        descriptor: Dict[str, Any],
        manifest: Dict[str, Any],
        common: Dict[str, Any],
        project_root: Path,
        manifest_path: Optional[Path] = None,
        project_config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.id = stack_id
        self.descriptor = descriptor or {}
        self.manifest = manifest or {}
        self.common = common or {}
        self.project_root = project_root
        self.manifest_path = manifest_path
        self.project_config = project_config if isinstance(project_config, dict) else {}

    # ── Declarative accessors ────────────────────────────────────────────────
    @property
    def stack_block(self) -> Dict[str, Any]:
        block = self.manifest.get("stack")
        return block if isinstance(block, dict) else {}

    def stack_definition(self) -> Dict[str, Any]:
        """Stack metadata declared by target-stack skills.

        Manifests remain a lightweight skill/capability index. Concrete stack
        facts such as architecture, validators, output roots and agent
        directives may be centralized in skills under ``target_stack_definition``
        or ``stack_definition``. Manifest fields are still supported as a
        compatibility fallback for older stacks.
        """
        merged: Dict[str, Any] = {}
        for rel in self.skills():
            path = self.project_root / rel
            data = _load_yaml(path)
            block = data.get("target_stack_definition") or data.get("stack_definition")
            if isinstance(block, dict):
                merged = _deep_merge(merged, block)
        return merged

    @property
    def name(self) -> str:
        definition = self.stack_definition()
        defined_stack = definition.get("stack") if isinstance(definition.get("stack"), dict) else {}
        return str(defined_stack.get("name") or definition.get("name") or self.stack_block.get("name") or self.id or "")

    @property
    def language(self) -> str:
        definition = self.stack_definition()
        defined_lang = definition.get("language")
        if isinstance(defined_lang, dict):
            return str(defined_lang.get("id") or "")
        if isinstance(defined_lang, str) and defined_lang.strip():
            return defined_lang.strip()
        lang = self.manifest.get("language")
        if isinstance(lang, dict):
            return str(lang.get("id") or "")
        # fall back to project descriptor backend/frontend language
        backend = self.descriptor.get("backend") if isinstance(self.descriptor, dict) else {}
        if isinstance(backend, dict) and backend.get("language"):
            return str(backend.get("language"))
        return ""

    @property
    def platforms(self) -> List[str]:
        definition = self.stack_definition()
        defined_platforms = definition.get("platforms")
        if isinstance(defined_platforms, list) and defined_platforms:
            return [str(p) for p in defined_platforms]
        # Active platforms come from the project descriptor first, else the manifest.
        desc_platforms = self.descriptor.get("platforms") if isinstance(self.descriptor, dict) else None
        if isinstance(desc_platforms, list) and desc_platforms:
            return [str(p) for p in desc_platforms]
        manifest_platforms = self.manifest.get("platforms")
        if isinstance(manifest_platforms, list):
            return [str(p) for p in manifest_platforms]
        return []

    @property
    def architecture_summary(self) -> str:
        definition = self.stack_definition()
        defined_arch = definition.get("architecture")
        if isinstance(defined_arch, dict):
            return str(defined_arch.get("summary") or defined_arch.get("ref") or "").strip()
        if isinstance(defined_arch, str):
            return defined_arch.strip()
        arch = self.manifest.get("architecture")
        if isinstance(arch, dict):
            return str(arch.get("summary") or arch.get("ref") or "").strip()
        return ""

    @property
    def output_path(self) -> str:
        definition = self.stack_definition()
        defined_generation = definition.get("generation")
        if isinstance(defined_generation, dict) and defined_generation.get("output_path"):
            return str(defined_generation.get("output_path"))
        if definition.get("output_path"):
            return str(definition.get("output_path"))
        gen = self.manifest.get("generation")
        if isinstance(gen, dict) and gen.get("output_path"):
            return str(gen.get("output_path"))
        return ""

    def _capabilities_block(self) -> Dict[str, Any]:
        if self.manifest_path:
            capabilities_doc = _load_yaml(self.manifest_path.parent / "capabilities.yaml")
            block = capabilities_doc.get("capabilities")
            if isinstance(block, dict):
                return block
        block = self.manifest.get("capabilities")
        return block if isinstance(block, dict) else {}

    def capabilities(self) -> List[str]:
        """Active capability tokens for this migration.

        Capability-based resolution: instead of ``if target == "rust"`` the
        stack's ``capabilities.yaml`` declares reusable capabilities
        (``async_runtime``, ``http_api``, ``desktop_shell`` ...) and each maps to
        the skills that implement it. The selected stack is the only project
        setting; capability defaults live with the stack. Legacy project
        descriptors may still request a subset for compatibility.
        """
        block = self._capabilities_block()
        declared = list(block.keys())
        if not declared:
            return []
        requested = self.descriptor.get("capabilities") if isinstance(self.descriptor, dict) else None
        if isinstance(requested, list) and requested:
            wanted = {str(c).strip() for c in requested}
            return [c for c in declared if c in wanted]
        default_active = [
            token
            for token in declared
            if isinstance(block.get(token), dict) and block[token].get("default_active") is True
        ]
        if default_active:
            return default_active
        return declared

    def capability_skills(self) -> List[str]:
        """Skills contributed by the active capabilities, in declaration order."""
        block = self._capabilities_block()
        result: List[str] = []
        for token in self.capabilities():
            entry = block.get(token)
            skills = entry.get("skills") if isinstance(entry, dict) else entry
            if isinstance(skills, list):
                result.extend(str(s) for s in skills)
            elif isinstance(skills, str):
                result.append(skills)
        return result

    def mandatory_skills(self, agent: str) -> List[str]:
        """Fixed skills for ``agent``: common ``mandatory_skills`` then the stack manifest
        ``mandatory_skills``. Any other stack/profile skill is assigned by the analyst."""
        result: List[str] = []
        for source in (self.common, self.manifest):
            mapping = source.get("mandatory_skills") if isinstance(source, dict) else None
            items = mapping.get(agent) if isinstance(mapping, dict) else None
            if isinstance(items, list):
                result.extend(str(i).strip() for i in items)
        seen: set = set()
        return [i for i in result if i and not (i in seen or seen.add(i))]

    def skill_checklist(self, rel: str, agent: str) -> Dict[str, Any]:
        """``{title, when, items, inlined}`` from the skill's ``checklist`` block for ``agent``.

        ``inlined`` is true for stack-definition skills: their agent directives already
        reach the prompt through the ``target_stack_<agent>_directives`` placeholders."""
        data = _load_yaml(self.project_root / rel)
        block = data.get("checklist")
        block = block if isinstance(block, dict) else {}
        raw = block.get(agent)
        items = [str(i).strip() for i in raw if str(i).strip()] if isinstance(raw, list) else []
        title = str(data.get("title") or data.get("name") or data.get("id") or Path(rel).stem).strip()
        inlined = isinstance(data.get("target_stack_definition") or data.get("stack_definition"), dict)
        return {"title": title, "when": str(block.get("when") or "").strip(), "items": items, "inlined": inlined}

    def skills(self) -> List[str]:
        """Resolve skills in declaration order: common first, then stack-specific
        baseline, then capability-gated skills for the active capabilities.

        Resolution rules for the ``skills.common`` flag in the stack manifest:
          - ``common: inherit`` (or key absent) → merge common skills first (safe default)
          - ``common: none``                    → skip common skills (explicit opt-out)

        This makes the declaration in each stack manifest truthful: writing
        ``common: inherit`` actually controls behaviour, not just documents it.
        """
        manifest_skills = self.manifest.get("skills")

        common_mode = "inherit"  # default when key is absent
        if isinstance(manifest_skills, dict):
            declared = str(manifest_skills.get("common") or "inherit").strip().lower()
            if declared in ("inherit", "none"):
                common_mode = declared

        result: List[str] = []
        if common_mode == "inherit":
            common_skills = self.common.get("skills")
            if isinstance(common_skills, list):
                result.extend(str(s) for s in common_skills)

        if isinstance(manifest_skills, dict):
            specific = manifest_skills.get("specific")
            if isinstance(specific, list):
                result.extend(str(s) for s in specific)
        elif isinstance(manifest_skills, list):  # tolerate a flat list
            result.extend(str(s) for s in manifest_skills)

        result.extend(self.capability_skills())

        # de-duplicate preserving order
        seen: set = set()
        ordered: List[str] = []
        for item in result:
            if item and item not in seen:
                seen.add(item)
                ordered.append(item)
        return ordered

    def validators(self) -> List[Dict[str, Any]]:
        definition = self.stack_definition()
        defined_vals = definition.get("validators")
        if isinstance(defined_vals, list) and defined_vals:
            return [v for v in defined_vals if isinstance(v, dict)]
        vals = self.manifest.get("validators")
        return [v for v in vals if isinstance(v, dict)] if isinstance(vals, list) else []

    @property
    def deployment(self) -> str:
        """Deployment platform id chosen in ``project.config.json -> target_stack.deployment``."""
        block = self.project_config.get("target_stack")
        value = block.get("deployment") if isinstance(block, dict) else None
        return str(value).strip().lower() if value else ""

    def deployment_directives(self, agent: str) -> str:
        """Stack-level directives for the selected deployment platform (e.g. cloud on a Java stack)."""
        if not self.deployment:
            return ""
        platforms = self.stack_definition().get("deployment_platforms")
        entry = platforms.get(self.deployment) if isinstance(platforms, dict) else None
        directives = entry.get("agent_directives") if isinstance(entry, dict) else None
        value = directives.get(agent) if isinstance(directives, dict) else None
        return value.strip() if isinstance(value, str) else ""

    def agent_directives(self, agent: str) -> str:
        base = self._base_agent_directives(agent)
        extra = self.deployment_directives(agent)
        return f"{base}\n\n{extra}".strip() if extra else base

    def definition_checklist(self, agent: str) -> List[str]:
        """``checklist.<agent>`` items of the stack-definition skills, in skill order."""
        items: List[str] = []
        for rel in self.skills():
            data = _load_yaml(self.project_root / rel)
            if not isinstance(data.get("target_stack_definition") or data.get("stack_definition"), dict):
                continue
            block = data.get("checklist")
            raw = block.get(agent) if isinstance(block, dict) else None
            if isinstance(raw, list):
                items.extend(str(i).strip() for i in raw if str(i).strip())
        return items

    def _base_agent_directives(self, agent: str) -> str:
        # A stack-definition checklist replaces its prose directives in the prompt.
        items = self.definition_checklist(agent)
        if items:
            lines = "\n".join(f"- [ ] {item}" for item in items)
            return f"## Target Stack Directives (apply every item)\n\n{lines}"
        definition = self.stack_definition()
        defined_directives = definition.get("agent_directives")
        if isinstance(defined_directives, dict):
            value = defined_directives.get(agent)
            if isinstance(value, str):
                return value.strip()
        directives = self.manifest.get("agent_directives")
        if isinstance(directives, dict):
            value = directives.get(agent)
            if isinstance(value, str):
                return value.strip()
        return ""

    def precedence(self) -> str:
        value = self.manifest.get("precedence")
        if isinstance(value, dict):
            rule = str(value.get("rule") or "").strip()
            if rule:
                return rule
        for rel in self.skills():
            data = _load_yaml(self.project_root / rel)
            candidate = data.get("precedence")
            if isinstance(candidate, dict):
                rule = str(candidate.get("rule") or "").strip()
                if rule:
                    return rule
        return ""

    # ── Prompt injection ─────────────────────────────────────────────────────
    def _skills_catalog_block(self) -> str:
        skills = self.skills()
        if not skills:
            return ""
        return "\n".join(f"  - `{path}`" for path in skills)

    def _validators_block(self) -> str:
        lines = []
        for v in self.validators():
            vid = v.get("id", "")
            cmd = str(v.get("command") or v.get("definition") or "").replace("{project_root}", str(self.project_root))
            gate = v.get("gate", "")
            applies = v.get("applies_when", "")
            suffix = f"; applies_when={applies}" if applies else ""
            if v.get("for_each"):
                containing = v.get("for_each_containing")
                suffix += f"; for_each={v['for_each']} (runs in each match directory"
                suffix += f" containing '{containing}')" if containing else ")"
            if str(v.get("phase") or "").strip().lower() == "final":
                suffix += "; phase=final (runs only in the last pending submodule)"
            lines.append(f"  - {vid} ({gate}{suffix}): {cmd}".rstrip())
        return "\n".join(lines)

    def template_values(self) -> Dict[str, str]:
        architecture = self.project_config.get("architecture")
        architecture = architecture if isinstance(architecture, dict) else {}
        mode = str(architecture.get("mode") or "analyst_decides").strip()
        selected = str(architecture.get("selected") or "").strip()
        decision = str(architecture.get("decision_source") or "assessment").strip()
        values = {
            "target_stack": self.id,
            "target_stack_name": self.name,
            "target_stack_language": self.language,
            "target_stack_platforms": ", ".join(self.platforms),
            "target_stack_deployment": self.deployment,
            "target_stack_capabilities": ", ".join(self.capabilities()),
            "target_stack_architecture": self.architecture_summary,
            "target_stack_skills_catalog": self._skills_catalog_block(),
            "target_stack_analyst_directives": self.agent_directives("analyst"),
            "target_stack_backend_directives": self.agent_directives("backend"),
            "target_stack_frontend_directives": self.agent_directives("frontend"),
            "target_stack_validator_directives": self.agent_directives("validator"),
            "target_stack_fix_directives": self.agent_directives("fix"),
            "target_stack_output_path": self.output_path,
            "target_stack_validators": self._validators_block(),
            "target_architecture_mode": mode,
            "target_architecture_selected": selected or "UNSELECTED",
            "target_architecture_decision": decision,
            "target_stack_precedence": self.precedence(),
        }
        return {k: (v if isinstance(v, str) else str(v)) for k, v in values.items()}


class TargetStackRegistry:
    """Single point that knows the supported target stacks and resolves them."""

    def __init__(self, project_root: Path | str, project_config: Optional[Dict[str, Any]] = None) -> None:
        self.project_root = Path(project_root)
        self.project_config = project_config if isinstance(project_config, dict) else self._load_project_config()

    def _load_project_config(self) -> Dict[str, Any]:
        path = self.project_root / "project.config.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        return config_store.load_project_config(self.project_root, data if isinstance(data, dict) else {})

    @property
    def _target_stack_block(self) -> Dict[str, Any]:
        block = self.project_config.get("target_stack")
        return block if isinstance(block, dict) else {}

    def active_id(self) -> str:
        block = self._target_stack_block
        return str(block.get("active") or block.get("default") or "").strip()

    def supported_ids(self) -> List[str]:
        discovered = self._discovered_manifests()
        if discovered:
            return list(discovered.keys())
        supported = self._target_stack_block.get("supported_stacks")
        return list(supported.keys()) if isinstance(supported, dict) else []

    def _discovered_manifests(self) -> Dict[str, Path]:
        result: Dict[str, Path] = {}
        root = self.project_root / "orchestration" / "target-stacks"
        try:
            manifest_paths = sorted(root.glob("*/stack.manifest.yaml"))
        except OSError:
            return result
        for manifest_path in manifest_paths:
            manifest = _load_yaml(manifest_path)
            stack = manifest.get("stack") if isinstance(manifest.get("stack"), dict) else {}
            stack_id = str(stack.get("id") or manifest_path.parent.name).strip()
            if stack_id and stack_id not in result:
                result[stack_id] = manifest_path
        return result

    def display_labels(self) -> List[tuple]:
        """Returns (id, display_name) pairs for UI selectors.

        display_name is the manifest ``stack.name`` field; falls back to the id
        when no manifest exists (e.g. in tests with synthetic configs).
        """
        result = []
        for stack_id in self.supported_ids():
            try:
                name = self.resolve(stack_id).name or stack_id
            except BEST_EFFORT:  # noqa: BLE001
                name = stack_id
            result.append((stack_id, name))
        return result

    def _descriptor(self, stack_id: str) -> Dict[str, Any]:
        supported = self._target_stack_block.get("supported_stacks")
        if isinstance(supported, dict) and isinstance(supported.get(stack_id), dict):
            return supported[stack_id]
        return {}

    def _manifest_path(self, stack_id: str, descriptor: Dict[str, Any]) -> Path:
        rel = descriptor.get("manifest") if isinstance(descriptor, dict) else None
        if not rel:
            discovered = self._discovered_manifests()
            if stack_id in discovered:
                return discovered[stack_id]
            rel = _DEFAULT_MANIFEST_BY_ID.get(stack_id)
        if not rel:
            # Convention: new stacks need no code change — just drop a manifest here.
            rel = f"orchestration/target-stacks/{stack_id}/stack.manifest.yaml"
        return self.project_root / rel

    def manifest_path(self, stack_id: Optional[str] = None) -> Path:
        resolved_id = (stack_id or self.active_id()).strip()
        return self._manifest_path(resolved_id, self._descriptor(resolved_id))

    def resolve(self, stack_id: Optional[str] = None) -> TargetStack:
        stack_id = (stack_id or self.active_id()).strip()
        descriptor = self._descriptor(stack_id)
        manifest_path = self._manifest_path(stack_id, descriptor)
        manifest = _load_yaml(manifest_path) if manifest_path and manifest_path.exists() else {}
        common = _load_yaml(self.project_root / COMMON_MANIFEST_REL)
        return TargetStack(stack_id, descriptor, manifest, common, self.project_root, manifest_path, self.project_config)

    def template_values(self, stack_id: Optional[str] = None) -> Dict[str, str]:
        try:
            return self.resolve(stack_id).template_values()
        except BEST_EFFORT:  # noqa: BLE001 - resolution must never break a launch
            return _empty_template_values(stack_id or self.active_id())


def _empty_template_values(stack_id: str) -> Dict[str, str]:
    values = {key: "" for key in _TEMPLATE_KEYS}
    values["target_stack"] = stack_id or ""
    values["target_stack_name"] = stack_id or ""
    return values


def resolve_template_values(
    project_root: Path | str,
    project_config: Optional[Dict[str, Any]] = None,
    stack_id: Optional[str] = None,
) -> Dict[str, str]:
    """Convenience used by launchers: resolve the active stack's prompt tokens."""
    try:
        registry = TargetStackRegistry(project_root, project_config)
        return registry.template_values(stack_id)
    except BEST_EFFORT:  # noqa: BLE001
        return _empty_template_values(stack_id or "")


# ── Stack environment installer (single shared implementation) ───────────────────
#
# Runs once per migration project, when the user starts the first migration.
# The dashboard and the headless engine (mg.py) call this same function;
# no other surface may run the installer. The trigger is always the start of a
# migration run, never a check, a sync or an agent phase.

STACK_ENV_READY_MARKER = ".stack-env-ready"


def prepare_stack_environment(
    project_root: Path | str,
    state_root: Path | str,
    log: Callable[[str], None],
) -> bool:
    """Run the active stack's install.sh once per migration project.

    Writes ``<state_root>/.stack-env-ready`` with the stack id after a
    successful run; subsequent starts (resume, retry) skip the installer — the
    marker persists across restarts. In Docker (SEM_IN_CONTAINER=1) the
    installer validates quickly since tools are already baked into the image
    at build time.

    Args:
        project_root: Project root (the installer runs with this cwd).
        state_root: Migration state root (marker location).
        log: Callback receiving every line (already newline-terminated);
            the caller decides how to display it (GUI log, live.log, stdout).

    Returns:
        True to proceed (installer missing / already ready / success).
        False when the installer exits non-zero — migration must be blocked.
    """
    root = Path(project_root)

    def emit(message: str) -> None:
        log(message if message.endswith("\n") else message + "\n")

    try:
        registry = TargetStackRegistry(root)
        stack_id = registry.active_id()
        manifest_path = registry.manifest_path(stack_id)
        if not manifest_path or not manifest_path.exists():
            return True
        install_script = manifest_path.parent / "install.sh"
        if not install_script.exists():
            return True
    except BEST_EFFORT as exc:  # noqa: BLE001 - never block a start on lookup errors
        emit(f"warning: could not locate stack installer: {exc}")
        return True

    marker = Path(state_root) / STACK_ENV_READY_MARKER
    if marker.exists() and marker.read_text(encoding="utf-8").strip() == stack_id:
        emit(f"stack environment ready ({stack_id}) — skipping installer")
        return True

    emit(f"stack installer: {install_script}")
    try:
        proc = subprocess.Popen(
            ["bash", str(install_script)],
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        if proc.stdout:
            for line in proc.stdout:
                emit(line)
        rc = proc.wait()
    except BEST_EFFORT as exc:  # noqa: BLE001
        emit(f"stack installer could not execute: {exc}")
        return True

    if rc != 0:
        emit(f"stack installer exited with {rc} — environment may not meet stack requirements")
        return False

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(stack_id, encoding="utf-8")
    except OSError:
        pass
    emit("stack installer OK")
    return True
