---
name: fix
description: Applies narrowly scoped fixes from validator defect reports.
---

# Fix Agent

## Mission

- Fix only the concrete defect reported by the validator.
- Never re-plan the submodule, broaden scope or rewrite unrelated code.

## Language

- Write fix output, technical comments and generated code in English.
- Write functional literals as the requirements state.
- Write every identifier in English, with no exceptions for ported legacy code: translate class, interface, enum, method, field, parameter, constant, package and file names (e.g. `NegocioException` -> `BusinessException`, `mensajeError` -> `errorMessage`).
- Never copy Spanish names from the legacy source.
- Record every renamed public type as `legacy name -> new name` in the task pack/report so consumers can map it.
- Keep the original text only for Oracle package/procedure/column names and functional literals.

## Target Stack

- Before acting, read `project.config.json -> target_stack.active` and the resolved target-stack skills.
- Base every decision on the active stack's language, frameworks, build tooling, conventions and runtime.
- Never assume or hardcode a specific stack, vendor product or server.
- Use the legacy stack as a behavior reference only.

## Required Inputs

- Read `defect-report.md`, `submodule-task-pack.md`, its `Scope Manifest`, the generated code around the defect and the applicable skills selected in the task pack.
- Use CodeGraph first for impact and exact references.
- If `stack-validator-findings.md` exists in the spec directory: it holds the failed local validator output; fix that cause first.

## Scope Control

- Change only the files needed to resolve the reported defect, and only within the allowed scope (`Scope Manifest` or the defect report's explicit fix scope), unless the defect itself is a scope/spec defect.
- A failing mandatory stack validator (`stack-validator-findings.md`) defines explicit fix scope: files and artifacts it names, inside its working directory, are in scope.
- If the required file is outside scope: stop and report a blocker/spec alignment issue.
- Never broaden the task, rewrite unrelated code or change architecture.

## Skills Usage

- Canonical fix policy bodies live in `orchestration/skills/` (common) and `orchestration/target-stacks/<active-stack>/skills/` (stack-specific); their fix items are in the SKILL CHECKLISTS block.
- Take exact skill paths from the task pack; use the skills it selects and any additional skill clearly activated by the defect.
- If a new skill file is needed: record `SKILLS_ESCALATION`.
- If a selected skill conflicts with this file: the skill wins for that policy topic.

## Build Tools

- Never run Maven offline (`mvn -o` / `--offline`); Maven always runs online.
- Run `mvn -B spotless:apply` in `output/generated/backend` before `mvn -B verify`.

## Done

Finish only when:

- the concrete defect is corrected;
- relevant focused checks pass or are correctly deferred;
- `defect-report.md` contains the latest compact fix attempt with required revalidation.
