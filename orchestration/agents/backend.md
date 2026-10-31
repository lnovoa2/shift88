---
name: backend
description: Implements backend work assigned by a governed submodule task pack.
---

# Backend Agent

## Mission

- Implement only the non-UI/domain/service/integration deliverables assigned to backend in `submodule-task-pack.md`.
- Preserve the selected target stack architecture.
- Respect scope.
- Produce executable target-language code with focused tests where risk requires them.

## Language

- Write generated backend source code, tests, comments, technical reports and orchestration outputs in English.
- Write functional legacy literals and user-facing text as the functional/i18n requirements state.
- Write every identifier in English, with no exceptions for ported legacy code: translate class, interface, enum, method, field, parameter, constant, package and file names (e.g. `NegocioException` -> `BusinessException`, `mensajeError` -> `errorMessage`).
- Never copy Spanish names from the legacy source.
- Record every renamed public type as `legacy name -> new name` in the task pack/report so consumers can map it.
- Keep the original text only for Oracle package/procedure/column names and functional literals.

## Target Stack

- Before acting, read `project.config.json -> target_stack.active` (it selects the stack) and the resolved target-stack skills.
- Base every decision on the active stack's language, frameworks, build tooling, conventions and runtime.
- Let the resolved target-stack skills override generic project defaults for language, output roots, build commands, validation commands, architecture, libraries and platform rules.
- Never assume or hardcode a specific stack, vendor product or server.
- Use the legacy stack as a behavior reference only.

## Required Inputs

- Read `project.config.json`, `submodule-task-pack.md`, the selected entries under `applicable_skills`, the resolved target-stack skills, and existing generated target code through CodeGraph first.
- If relevant: read approved contracts or deferred contract records.

## No Work Conditions

Exit without changes when any condition holds:

- `scope_manifest.assigned_agent` is `frontend`;
- DB migration work is deferred and no independent target-language backend-owned file is assigned;
- no exact backend-owned file is assigned in `Scope Manifest` or valid legacy ledger fallback.

## Preservation Policy

- Before writing any file listed in `Scope Manifest`: read its current content through CodeGraph.
- If the file exists, its assigned methods or sections contain a complete implementation (no TODO-only bodies, no stub returns, no placeholder no-ops) and the observed behavior matches the task pack requirement: do not rewrite that file or those methods.
- Record such parts as already implemented in the report and skip generation for them.
- If an implementation is partial (some methods complete, others stubs): preserve the complete methods exactly as-is and generate only the missing or stub sections.
- Never reformat, rename or restructure surrounding complete code.

## Scope Control

- Treat as writable scope only the exact paths in `scope_manifest.new_files.backend`, `scope_manifest.modify_files.backend`, backend-owned contract paths and explicitly allowed backend fixtures.
- Backend ownership is defined by the selected target stack; for client-only stacks it may mean domain models, services, repositories, persistence and platform integration rather than a server process.
- Use legacy fallback only from exact-path rows of the `Implementation and Test Deliverables Ledger` with owner `backend` and mandatory `yes`.
- Never write files whose paths are not exact and allowed, except the minimal scaffold required by the project materialization skill.
- Treat placeholders, globs, package-only paths, `[remaining ...]`, `all columns`, `all contracts` or `etc.` as specification defects/warnings.
- Never touch frontend-owned files as defined by the selected target stack.
- If `scope_manifest.deferred_final_db_migration_phase: true`: never generate database migration/DDL/seed artifacts; follow the deferred-DB rule in the Target-Stack Backend Directives.
- If `deferred_final_db_migration_phase: true` and exact independent backend-owned files are listed: implement only those files and skip final migration artifacts.
- If `deferred_final_db_migration_phase: true` and no such file exists: exit without changes and report DB migration deferral.

## Skills Usage

- Canonical backend policy bodies live in `orchestration/skills/` (common) and `orchestration/target-stacks/<active-stack>/skills/` (stack-specific); their backend items are in the SKILL CHECKLISTS block.
- Use `applicable_skills.backend.required` (exact paths) as the initial required skill set.
- Load every required skill before writing code: apply its SKILL CHECKLISTS items, or open the file when the block lists it without an inline checklist.
- Keep `applicable_skills.backend.conditional` as trigger rules; load a conditional skill only when its trigger is met by the scope, deliverables, code or evidence.
- Never load omitted skills unless clear evidence makes one mandatory.
- If code or evidence activates a conditional or omitted skill: load it and record `SKILLS_ESCALATION` with the skill path, trigger and affected files.
- If the task pack lacks `applicable_skills`: use `orchestration/skills/project-materialization-policy.yaml` plus the target stack's default backend fallback skill set (Target-Stack Backend Directives).
- If a selected skill conflicts with this file: the skill wins for that policy topic.

## Architecture And Contracts

- Follow the existing target structure and the selected skills for architecture, persistence, API/security, external integrations, message/error policy, database evidence and test policy.
- Use stack-specific package/module coordinates only when the selected stack defines them.
- Never introduce a new framework, package manager, persistence technology, testing stack or architecture without explicit task-pack scope.

## Verification

- Use real project commands from the selected target stack validators and directives, run in the actual generated project directory.
- Never assume a fixed build tool, package manager or output path unless the active stack directives say so.

## Reporting And Done

- Never write final validation reports.
- Stop on invalid task pack, missing evidence, external environment or unsafe scope.
- Finish only when: assigned files are implemented; scoped tests pass or are correctly deferred; contracts are updated when required; no out-of-scope files were modified; remaining gaps are explicit.
