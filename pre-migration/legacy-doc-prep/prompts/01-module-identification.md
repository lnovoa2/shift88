# Prompt 1: Platform Module Identification

## Objective

- Survey the whole codebase and enumerate every module that makes up the platform; leave no directory or artifact unaccounted for (this first phase's completeness is decisive for everything downstream).
- Produce the three system-wide records that later per-module and per-submodule phases cannot assemble on their own: a file-to-module coverage inventory, a single parameter registry and an initial cross-module discrepancy log.
- Keep the structural criterion throughout: a module is a major functional area that owns its own grouping of directories/artifacts.

## Prerequisites

- **Output language — STRICT**: write every generated artifact (`.md` prose and the descriptive text of `.json`) **entirely in [OUTPUT_LANGUAGE]** — titles, headings, section names, field labels, descriptions and table headers.
- Never translate JSON keys and identifiers (`mod_*`, `sub_*`, `param_*`, `disc_*`); they belong to the machine contract.
- **Language/stack agnosticism**: behave identically regardless of language, paradigm or era of the codebase (COBOL, classic Visual Basic, Prolog, Python, Java, C/C++, Delphi/Pascal, assembly, or any proprietary/legacy language).
- Treat every file-type or directory example below as illustrative; map it to the equivalent organizational unit of the actual stack (copybooks/JCL/paragraphs in COBOL, forms/modules in classic VB, fact/rule files in Prolog).
- Never assume a UI/backend split or the presence of a database if the stack has none.

## Instructions

### 1. Full Tree Walk

- Traverse the project from its root and list every directory and every logic artifact.
- Start with (adapt to the stack): `find . -type d -not -path '*/.*'` and `find . -type f -not -path '*/.*'`.
- If the stack has no conventional directory tree (e.g. mainframe libraries): use the equivalent naming/library conventions.

### 2. Signal-vs-Noise Classification (mandatory)

- Tag each directory/artifact with one of these natures; never let noise inflate the logic count:
  - **logic** — the system's own business code.
  - **build** — packaging, compilation, dependency manifests, build-time smoke tests.
  - **assets** — binaries (images, icons, audio, fonts); excluded from the logic file count.
- Flag any **dead/unreachable/deprecated** code you already spot here (broken imports, callerless files, permanently-off flags) as inactive; never treat it as current behavior.

### 3. Module Definition

- Group functional areas into modules. Each module:
  - owns its own grouping of directories/artifacts;
  - delivers a cohesive piece of business functionality;
  - carries a `class` label (logic / build / assets / mixed) so that build and asset modules are still documented but clearly kept out of the business-logic count.
- Assign each module an `id` (`mod_NN`), a `title`, a short `code`, its `class`, and `state: "0"`.

### 4. Per-Module Documentation Fields

- For each module, capture: name, primary directory/directories, related directories, a 2–3 sentence description of what it does, and its class.

### 5. Completeness Rule

- Assign every logic file to exactly one module.
- Never skip a directory because its purpose is unclear.
- If something fits no existing module: create one.
- Assign build/asset/dead artifacts too, under their corresponding class, so they do not distort the logic tally.

### 6. File-to-Module Coverage Inventory (coverage proof)

- Produce an explicit inventory that lists every logic file and the module it belongs to.
- Treat this inventory as **authoritative**: the union of the file-to-submodule maps that Phase 2 will emit must reproduce it exactly (no logic file unassigned, none assigned twice).
- Record excluded binary assets and detected dead code separately.

### 7. Parameter Registry (single source of truth)

- Sweep the system for constants and parameters that govern behavior: thresholds, timings, calculation factors, lookup tables, contract-like text, configuration defaults.
- Declare each one **once** with a stable `param_*` id, its literal value, unit, source (`file:line`) and, when already visible, the submodules that consume it.
- Phases 2 and 3 reference these ids instead of restating literal values, so migration never inherits duplicated, divergent copies.

### 8. Cross-Module Consistency Sweep (discrepancy seed)

- Using the whole-system view, record only **confirmed** inconsistencies (never suspicions), each with both behaviors and their sources:
  - the same business constant/rule appearing with divergent values or logic across different modules (`cross_unit`);
  - code whose actual behavior contradicts its own comment, name or attached documentation (`code_vs_comment`).
- Keep this log cumulative; Phases 2 and 3 append to it.

### 9. Referential Integrity

- Before closing, verify there are no duplicate module ids.
- Before closing, verify that every logic file in the inventory maps to exactly one module.

### 10. Machine-Readable Output

- Create `01-modulos-plataforma-json-extracted.json` under `/documentation/modules`, following this schema exactly (illustrative values shown):
```json
{
  "metadata": {"analysis_date": "2026-09-17", "total_modules": 7, "version": "1.0", "coverage": "100%"},
  "modules": [
    {"id": "mod_01", "title": "Application Core & Orchestration", "code": "CORE", "class": "logic", "state": "0"},
    {"id": "mod_07", "title": "Build & Packaging", "code": "BUILD", "class": "build", "state": "0"}
  ],
  "coverage": {
    "logic_files_total": 0,
    "logic_files_assigned": 0,
    "coverage_pct": 100,
    "file_to_module": [
      {"file": "path/rel/file.ext", "module_id": "mod_01", "class": "logic", "note": "primary"}
    ],
    "excluded_binary_assets": {"count": 0, "files": []},
    "dead_code": [{"file": "path/rel/file.ext", "reason": "callerless; imports a removed symbol"}]
  },
  "parameters": [
    {"id": "param_example_threshold", "name": "posture threshold", "value": "0.85", "unit": "ratio", "source": "file.ext:120", "used_by": []}
  ],
  "discrepancies": [
    {"id": "disc_001", "type": "cross_unit", "description": "...", "behavior_a": {"summary": "...", "source": "a.ext:10"}, "behavior_b": {"summary": "...", "source": "b.ext:44"}, "modules": ["mod_02", "mod_05"]}
  ]
}
```
- Use one of `cross_capa`, `cross_unit`, `code_vs_comment` as the discrepancy `type`.

### 11. Human-Readable Output

- Create `01-modulos-plataforma.md` under `/documentation/modules`:
```markdown
# Platform Module Map

**Date**: [Date] | **Pipeline version**: 1.0 | **Coverage**: [N]/[N] logic files ([%])

## Summary
Total modules: [N] ([X] logic, [Y] build, [Z] assets)

## Module Index
| id | Title | Code | Class |
|----|-------|------|-------|

## Module Detail
### mod_01 — [Title]
- **Primary directory**: `[path]`
- **Related directories**: `[paths]`
- **Description**: [2–3 sentences]
- **Class**: [logic / build / assets / mixed]

## Coverage Verification
- Logic files inventoried: [N] · assigned to a module: [N] · coverage: [%]
- Binary assets excluded: [N] · files flagged as dead code: [N]

## Global Parameters
Total registered: [N] (see `parameters` in the JSON)

## Cross-Module Discrepancies (seed)
Total: [N] ([X] cross_unit, [Y] code_vs_comment)

## Notes
[Shared foundations, schema debt, or other relevant observations]
```

### 12. Analysis Approach

1. Walk the tree; list directories and files.
2. Read the build/project descriptors to understand the layout (or use naming conventions when the stack has no build tooling).
3. Inspect the main source areas to spot functional areas and classify signal vs. noise.
4. Identify presentation/interaction and data areas (whichever the stack has).
5. Extract parameters and run the cross-module consistency sweep.
6. Cross-check everything to confirm completeness and referential integrity.

### 13. Next Step

- This map feeds **Prompt 2** (per-module submodule analysis) and **Prompt 3** (per-submodule functional specification).
- The coverage inventory, parameter registry and discrepancy log are cross-cutting; the later phases consume and extend them.

## Success Criteria (verify each before finishing)

- [ ] Every directory/file accounted for and classified (logic/build/assets/dead).
- [ ] The logic count is not inflated by build artifacts or dead code.
- [ ] A complete file-to-module inventory, a parameter registry and a discrepancy seed all exist.
- [ ] No duplicate module ids; logic coverage verified at 100%.
