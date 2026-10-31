"""Deterministic guard: generated poms must not depend on legacy library coordinates.

Legacy coordinates come from the active stack's ``corporate_libs_catalog`` and from
the poms of the legacy libraries. Any match in a generated pom.xml is an ERROR that
is routed to the fix agent before Maven runs.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, List, Optional, Set, Tuple

import yaml
from java_code_guard import ERROR, Finding

RULE = "legacy-library-dependency"
_SKIPPED_DIRS = {"specs", "reports", ".migration-state", "target", "node_modules", ".git"}
_DEPENDENCY = re.compile(r"<dependency>(.*?)</dependency>", re.S)
_TAG = r"<{0}>\s*([^<\s]+)\s*</{0}>"


def _tag(block: str, name: str) -> str:
    match = re.search(_TAG.format(name), block)
    return match.group(1).strip() if match else ""


def _coordinate(maven: str) -> Optional[Tuple[str, str]]:
    parts = str(maven or "").strip().split(":")
    return (parts[0], parts[1]) if len(parts) >= 2 and parts[0] and parts[1] else None


def _catalog_coordinates(project_root: Path, stack_id: str) -> Set[Tuple[str, str]]:
    stacks = project_root / "orchestration" / "target-stacks"
    candidates = [stacks / stack_id.replace("_", "-"), stacks / stack_id]
    roots = [path for path in candidates if path.is_dir()] or [path for path in stacks.glob("*") if path.is_dir()]
    found: Set[Tuple[str, str]] = set()
    for root in roots:
        for skill in (root / "skills").glob("*.yaml"):
            try:
                data = yaml.safe_load(skill.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                continue
            catalog = data.get("corporate_libs_catalog") if isinstance(data, dict) else None
            if not isinstance(catalog, dict):
                continue
            for entry in catalog.values():
                coord = _coordinate(entry.get("maven")) if isinstance(entry, dict) else None
                if coord:
                    found.add(coord)
    return found


def _legacy_lib_coordinates(legacy_libs_root: Optional[Path]) -> Set[Tuple[str, str]]:
    found: Set[Tuple[str, str]] = set()
    if not legacy_libs_root or not legacy_libs_root.is_dir():
        return found
    for pom in _poms(legacy_libs_root):
        try:
            text = pom.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        head = _DEPENDENCY.sub("", re.sub(r"<parent>.*?</parent>", "", text, flags=re.S))
        parent = re.search(r"<parent>(.*?)</parent>", text, re.S)
        group = _tag(head, "groupId") or (_tag(parent.group(1), "groupId") if parent else "")
        artifact = _tag(head, "artifactId")
        if group and artifact:
            found.add((group, artifact))
    return found


def legacy_coordinates(project_root: Path, stack_id: str, legacy_libs_root: Optional[Path] = None) -> Set[Tuple[str, str]]:
    return _catalog_coordinates(project_root, stack_id) | _legacy_lib_coordinates(legacy_libs_root)


def _poms(root: Path) -> Iterable[Path]:
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir():
                if entry.name not in _SKIPPED_DIRS:
                    stack.append(entry)
            elif entry.name == "pom.xml":
                yield entry


def scan_poms(generated_root: Path, legacy: Set[Tuple[str, str]]) -> List[Finding]:
    """Flag dependencies whose groupId:artifactId matches a legacy library.

    The artifactId alone also matches (case-insensitive) because legacy poms often
    declare a different groupId than the catalog for the same artifact.
    """
    by_artifact = {artifact.lower() for _, artifact in legacy}
    findings: List[Finding] = []
    for pom in sorted(_poms(generated_root)):
        text = pom.read_text(encoding="utf-8", errors="replace")
        rel = str(pom.relative_to(generated_root))
        for block in _DEPENDENCY.finditer(text):
            group, artifact = _tag(block.group(1), "groupId"), _tag(block.group(1), "artifactId")
            if (group, artifact) in legacy or artifact.lower() in by_artifact:
                line = text.count("\n", 0, block.start()) + 1
                findings.append(Finding(
                    ERROR, RULE, rel, line,
                    f"legacy library {group}:{artifact} must not be a dependency; use the 'Library decisions' "
                    "of the task pack (target-stack equivalent, removal or in-library implementation)",
                ))
    return findings


def render_report(findings: List[Finding]) -> str:
    lines = [
        "# Library guard findings",
        "",
        "Generated poms must not depend on legacy libraries. Apply the task pack 'Library decisions':",
        "managed target-stack dependency, removal, or a small implementation inside the migrated library.",
        "",
    ]
    lines.extend(f"- {item.render()}" for item in findings)
    return "\n".join(lines) + "\n"


_BLOCKED_STATUS = re.compile(r"(?im)^\W*status\W+.*\bBLOCKED\b")
_DECISIONS_HEADING = re.compile(r"(?im)^#{1,6}\s*(?:\d+[.)]?\s*)?library decisions\b.*$")


# One fenced block at a time: a lazy match spanning earlier yaml blocks breaks parsing.
_YAML_BLOCK = re.compile(r"```ya?ml[^\n]*\n(.*?)```", re.S)
_SCOPE_KEY = re.compile(r"\bscope_manifest\s*:")


def _plans_pom(task_pack: str) -> bool:
    """True when the Scope Manifest creates or modifies a pom.xml.

    Only `new_files`/`modify_files` count; forbidden or out-of-scope mentions do not.
    Without a parseable manifest, fall back to any pom.xml mention (conservative).
    """
    block = next((m.group(1) for m in _YAML_BLOCK.finditer(task_pack) if _SCOPE_KEY.search(m.group(1))), None)
    if block is None:
        return "pom.xml" in task_pack
    try:
        manifest = (yaml.safe_load(block) or {}).get("scope_manifest")
    except (yaml.YAMLError, AttributeError):
        return "pom.xml" in task_pack
    if not isinstance(manifest, dict):
        return "pom.xml" in task_pack
    planned: List[str] = []
    for key in ("new_files", "modify_files"):
        section = manifest.get(key)
        groups = section.values() if isinstance(section, dict) else [section]
        for group in groups:
            if isinstance(group, list):
                planned.extend(str(item) for item in group)
            elif isinstance(group, str):
                planned.append(group)
    return any(Path(item.strip()).name == "pom.xml" for item in planned)


def undecided_legacy_libraries(
    task_pack: str, legacy_code_root: Path, legacy: Set[Tuple[str, str]]
) -> List[str]:
    """Legacy libraries declared by the legacy root pom that the task pack does not decide.

    A pack that plans a pom.xml must record, under 'Library decisions', one decision
    (replacement, removal or in-library implementation) per legacy library the legacy
    pom depends on. BLOCKED packs and packs whose Scope Manifest does not plan a
    pom.xml in new_files/modify_files are exempt (prose or forbidden mentions do not count).
    """
    if _BLOCKED_STATUS.search(task_pack) or not _plans_pom(task_pack):
        return []
    pom = legacy_code_root / "pom.xml"
    if not pom.is_file():
        return []
    by_artifact = {artifact.lower() for _, artifact in legacy}
    text = pom.read_text(encoding="utf-8", errors="replace")
    declared = sorted({
        _tag(block.group(1), "artifactId")
        for block in _DEPENDENCY.finditer(text)
        if _tag(block.group(1), "artifactId").lower() in by_artifact
    })
    heading = _DECISIONS_HEADING.search(task_pack)
    section = task_pack[heading.end():].lower() if heading else ""
    return [artifact for artifact in declared if artifact.lower() not in section]
