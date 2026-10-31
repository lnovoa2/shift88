"""Model-based, fail-closed review of one skill against its stack and common governance."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import config_store
import skill_progress
import stack_builder as sb
import yaml
from agent_step import resolve_selection
from error_groups import BEST_EFFORT
from stack_builder_model import json_response

RECIPE = "orchestration/recipes/skill-review.yaml"
MAX_CATALOG_ENTRY = 2400
MAX_REVIEW_BATCH = 70000
_CACHE: dict[str, dict[str, list[dict[str, str]]]] = {}


def _failure(reason: str) -> dict[str, Any]:
    return {"errors": [{"code": "semantic.unavailable", "message": reason}], "warnings": [], "summary": ""}


def _summary(raw: str) -> str:
    data = yaml.safe_load(raw)
    if not isinstance(data, dict):
        return raw[:MAX_CATALOG_ENTRY]
    fields = {key: str(data[key])[:220] for key in ("id", "title", "purpose", "description") if data.get(key)}
    checklist = data.get("checklist")
    if isinstance(checklist, dict):
        fields["guidance"] = {}
        for role, instructions in checklist.items():
            if isinstance(instructions, str):
                fields["guidance"][role] = instructions[:130]
            elif isinstance(instructions, list):
                samples = [item[:100] for item in instructions if isinstance(item, str)]
                fields["guidance"][role] = samples[:1] + samples[-1:] if len(samples) > 1 else samples
    prioritized = ("principle", "forbidden", "authority_rules", "target_stack_definition", "stack_definition")
    for key in [*prioritized, *(k for k in data if k not in {*prioritized, *fields, "checklist"})]:
        if key not in data:
            continue
        excerpt = str(data[key])[:180]
        fields[key] = excerpt
        if len(json.dumps(fields, ensure_ascii=False)) > MAX_CATALOG_ENTRY:
            del fields[key]
    return json.dumps(fields, ensure_ascii=False)[:MAX_CATALOG_ENTRY]


def _prompt(template: str, values: dict[str, Any]) -> str:
    import re

    return re.sub(
        r"\{\{\s*(\w+)\s*\}\}",
        lambda match: (
            json.dumps(values[match.group(1)], ensure_ascii=False) if match.group(1) in values else match.group(0)
        ),
        template,
    )


ISSUE_CODES = {"duplicate", "conflict", "incongruence", "quality"}
SEVERITIES = {"error", "warning"}


def _check_verdict(response: Any, batch: dict[str, str], candidate: str) -> tuple[dict[str, Any], str]:
    """Normalise harmless deviations and describe the first real contract violation ("" when valid)."""
    if not isinstance(response, dict):
        return {}, "the answer must be one JSON object."
    assessment, issues = response.get("assessment"), response.get("issues")
    if not isinstance(assessment, str) or len(assessment.strip()) < 24:
        return response, "`assessment` must be a text of at least 24 characters."
    if not isinstance(issues, list):
        return response, "`issues` must be a list (empty when there are no issues)."
    try:
        candidate_id = str((yaml.safe_load(candidate) or {}).get("id") or "")
    except (yaml.YAMLError, AttributeError):
        candidate_id = ""
    allowed = [*batch, "stack", "candidate"]
    for number, item in enumerate(issues, 1):
        if not isinstance(item, dict):
            return response, f"issue {number} must be an object."
        if item.get("reference") in {candidate_id, "candidate.yaml", "the candidate", "Candidate"} and candidate_id:
            item["reference"] = "candidate"
        for key in ("reason", "evidence"):
            if isinstance(item.get(key), (list, dict)):
                item[key] = json.dumps(item[key], ensure_ascii=False)
        if item.get("severity") not in SEVERITIES:
            return response, f"issue {number}: `severity` must be one of {sorted(SEVERITIES)}."
        if item.get("code") not in ISSUE_CODES:
            return response, f"issue {number}: `code` must be one of {sorted(ISSUE_CODES)}."
        if item.get("reference") not in allowed:
            return response, f"issue {number}: `reference` must be exactly one of {allowed}."
        if not all(isinstance(item.get(key), str) and item[key].strip() for key in ("reason", "evidence")):
            return response, f"issue {number}: `reason` and `evidence` must be non-empty text."
    return response, ""


def review(root: Path, dirname: str, candidate: str, *, editing: str = "") -> dict[str, Any]:
    paths = sorted((root / sb.STACKS_REL / dirname / "skills").glob("*.yaml"))
    paths += sorted((root / sb.CORE_SKILLS_REL).glob("*.yaml"))
    documents = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in paths
        if not (path.stem == editing and path.parent.parent.name == dirname)
    }
    stack_dir = root / sb.STACKS_REL / dirname
    context = {
        name: (stack_dir / name).read_text(encoding="utf-8")
        for name in ("stack.manifest.yaml", "capabilities.yaml")
        if (stack_dir / name).is_file()
    }
    if not context:
        context = {
            "draft_stack": config_store.get_setting(root, "stack_draft", dirname.replace("-", "_"), {"id": dirname})
        }
    context["common.manifest.yaml"] = (root / sb.COMMON_MANIFEST_REL).read_text(encoding="utf-8")
    try:
        selection = resolve_selection(root, fetch_missing=False, agent_name="skill_creator")
        if selection.errors:
            return _failure("Skill Creator is not ready: " + "; ".join(selection.errors))
        recipe = yaml.safe_load((root / RECIPE).read_text(encoding="utf-8"))
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    str(root),
                    dirname,
                    editing,
                    candidate,
                    context,
                    documents,
                    recipe,
                    selection.runner,
                    selection.provider,
                    selection.resolved_model,
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        if fingerprint in _CACHE:
            return _CACHE[fingerprint]
        preview = {rel: _summary(raw) for rel, raw in documents.items()}
        skill_progress.report(f"Review 1/2: selecting related skills to compare ({len(documents)} available)")
        shortlist = json_response(
            root,
            _prompt(
                recipe["screening_prompt"],
                {
                    "candidate": candidate,
                    "stack_context": context,
                    "catalog": preview,
                },
            ),
            selection,
        )
        relevant = shortlist.get("relevant")
        if not isinstance(relevant, list) or any(not isinstance(rel, str) or rel not in documents for rel in relevant):
            return _failure("Skill Creator did not return valid comparison paths. Retry validation.")
        definition = None
        for rel in documents:
            if rel.startswith(f"{sb.STACKS_REL}/{dirname}/"):
                data = sb._load(root / rel)
                if data.get("target_stack_definition") or data.get("stack_definition"):
                    definition = rel
                    break
        selected = list(dict.fromkeys([*([definition] if definition else []), *relevant]))
        batches: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for rel in selected:
            if current and sum(len(value) for value in current.values()) + len(documents[rel]) > MAX_REVIEW_BATCH:
                batches.append(current)
                current = {}
            current[rel] = documents[rel]
        batches.append(current)
        errors: list[dict[str, str]] = []
        warnings: list[dict[str, str]] = []
        summaries: list[str] = []
        for number, batch in enumerate(batches, 1):
            skill_progress.report(
                f"Review 2/2: comparing against {len(batch)} related skill(s)"
                + (f" (batch {number}/{len(batches)})" if len(batches) > 1 else ""))
            values = {
                "candidate": candidate,
                "stack_context": context,
                "selected": batch,
                "allowed_references": [*batch, "stack", "candidate"],
            }
            prompt = _prompt(recipe["review_prompt"], values)
            response, problem = {}, ""
            for attempt in range(2):
                retry = (
                    "" if not problem else
                    f"\n\nYour previous answer broke the output contract: {problem} "
                    "Return the corrected JSON object only, following the contract exactly."
                )
                if problem:
                    skill_progress.report("Review 2/2: the model broke the output contract, retrying")
                response = json_response(root, prompt + retry, selection)
                response, problem = _check_verdict(response, batch, candidate)
                if not problem:
                    break
            if problem:
                return _failure(f"Skill Creator broke the review contract twice ({problem}). Retry validation.")
            summaries.append(response["assessment"].strip())
            for item in response["issues"]:
                issue = {
                    "code": f"semantic.{item['code']}",
                    "message": f"{item['reference']}: {item['reason']} Evidence: {item['evidence']}",
                }
                (errors if item["severity"] == "error" else warnings).append(issue)
        result = {"errors": errors, "warnings": warnings, "summary": " ".join(summaries)}
        if len(_CACHE) >= 32:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[fingerprint] = result
        return result
    except BEST_EFFORT:  # noqa: BLE001 - never certify a skill after a failed model call
        return _failure(
            "Skill Creator content review could not complete. Check its provider/model and retry; "
            "the skill was not approved."
        )
