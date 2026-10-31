# Prompt 2: Submodule Analysis

## Objective

- Break a single module down into all of its submodules, preserving the structural model (a submodule is a cohesive unit anchored to concrete files/artifacts).
- Attach to each submodule the information that drives a safe migration: a dependency graph, behavioral signals, a risk score and a depth tier.
- Produce a file-to-submodule coverage map; this intermediate phase guarantees full coverage before the detailed specification.

## Prerequisites

- **REQUIRED**: Prompt 1 completed, with `/documentation/modules/01-modulos-plataforma-json-extracted.json` and `01-modulos-plataforma.md` available.
- Run **once per module** identified in Phase 1.
- **Output language — STRICT**: write all generated text in **[OUTPUT_LANGUAGE]**.
- Never translate JSON keys and identifiers.
- **Language/stack agnosticism**: work identically across languages/paradigms/eras.
- Treat any file-type or classification label below as illustrative; map it to the actual stack's constructs (paragraphs/copybooks/JCL in COBOL, forms/modules/classes in classic VB, predicate/rule files in Prolog).
- Never assume a UI/backend split or a database if the stack lacks them.
- **Target module**: [TARGET_MODULE]

## Instructions

### 1. Submodule Identification

- Examine every logic artifact of the module (source files, screen/form definitions, styles, data scripts, configuration, entry points/services, data models, components).
- Group them into cohesive submodules, each anchored to one or more files.
- Place **every logic file in the module in exactly one submodule**.

### 2. Dynamic Classification (not a fixed enum)

- Define each submodule's `type` by **what discovery actually finds**; never force it into a closed list.
- Use these non-exhaustive starting points and rename, split or merge them as the real code requires: core/business-logic components, presentation/interaction components, data components, interface/integration components, configuration/parameterization components, shared/utility components.
- If a distinct architectural layer appears (rules engine, batch scheduler, reporting layer, state machine): give it its own category instead of forcing it into the nearest existing one.

### 3. Per-Submodule Dependency Graph

- For each submodule, build a graph record with:
  - `id` = `sub_NN_MM` (NN = parent module number), `module_id`, `title`, and a one-sentence `role`.
  - `files`: the files assigned 1:1 (relative paths).
  - `type`: the dynamic category from §2.
  - `dependencies.internal`: ids of other submodules/modules it depends on — **every id must resolve** to a real one (referential integrity).
  - `dependencies.external`: for external libraries/frameworks, only the integration point (what is used and why), never their internal implementation.
  - `signals`: whichever apply from the catalog below.
  - `active`: `false` when the submodule is dead/deprecated/unreachable.
- Signal catalog (non-exhaustive): `has_algorithm_precision`, `data_driven_rules`, `state_machine_or_workflow`, `conditional_navigation`, `cross_layer_validation`, `has_interactive_ui`, `external_integration`, `trivial_passthrough`, `dead_or_deprecated`.

### 4. Risk Score and Tier

- Assign a `risk_score` (0–100) reflecting the density and impact of high-risk signals (algorithmic precision, state machines, cross-layer validation, conditional navigation).
- Derive a `tier` that governs the depth of Phase 3:
  - **D (Deep)** — algorithmic precision/rounding, state machines/workflows, cross-layer validation, or conditional navigation. Highest downstream depth.
  - **S (Standard)** — data-driven rules, interactive UI without complex navigation, or external integration only.
  - **L (Light)** — trivial passthrough, pure constants with no logic, or dead/deprecated code.
- Be consistent: a submodule with precision algorithms or conditional navigation is D; one that is only constants or passthrough is L.

### 5. Relationship Mapping

- Document how submodules interact: data flow, call hierarchy, interaction↔logic mapping (UI↔backend or the stack's equivalent), and which submodules touch which data entities/tables.
- Adapt the nodes to the real flow of the stack.

### 6. File-to-Submodule Coverage (1:1)

- Emit a coverage block for the module: one row per logic file, pointing at its `submodule_id`.
- Reconcile the count with this module's slice of the Phase 1 inventory (nothing unassigned; assets and dead code noted apart).

### 7. Discrepancies and Parameters (feed the global records)

- If you find inconsistencies (cross-layer, cross-submodule, or code-vs-comment): **append** them as new entries to the discrepancy log started in Phase 1 (`01-modulos-plataforma-json-extracted.json` → `discrepancies`), each with both behaviors and sources.
- If you find behavior-governing constants not yet registered: add them to the parameter registry with a `param_*` id; never leave duplicated literals scattered around.

### 8. Machine-Readable Output

- Create `02-[TARGET_MODULE]-submodulos-json-extracted.json` in `/documentation/modules/02-[TARGET_MODULE]` (replace any slash in a name with `-`), following this schema exactly:
```json
{
  "metadata": {"analysis_date": "2026-09-17", "module_id": "mod_0X", "total_submodules": 0, "version": "1.0", "coverage": "100%"},
  "submodules": [
    {
      "id": "sub_0X_01",
      "module_id": "mod_0X",
      "title": "[Submodule title]",
      "role": "[what it does, one sentence]",
      "type": "[dynamic category]",
      "files": ["path/rel/file.ext"],
      "dependencies": {"internal": ["sub_0Y_0Z", "mod_0W"], "external": ["library-name (what it is used for)"]},
      "signals": ["has_algorithm_precision"],
      "risk_score": 70,
      "tier": "D",
      "active": true,
      "state": "0"
    }
  ],
  "coverage": {
    "logic_files_total": 0,
    "logic_files_assigned": 0,
    "coverage_pct": 100,
    "file_to_submodule": [{"file": "path/rel/file.ext", "submodule_id": "sub_0X_01", "note": "primary"}],
    "dead_code": []
  }
}
```

### 9. Human-Readable Output

- Create `02-[TARGET_MODULE].md` in `/documentation/modules/02-[TARGET_MODULE]`:
```markdown
# Submodules of Module: [TARGET_MODULE]

**Parent module**: [TARGET_MODULE] ([mod_0X]) | **Date**: [Date] | **Source**: `01-modulos-plataforma.md`

## Summary
Total submodules: [N]

### Distribution by Type
*(one row per category actually found — not a fixed list)*
| Type | Count |
|------|-------|

### Distribution by Tier
| Tier | Count | % |
|------|-------|---|

## Submodule Index
| id | Title | Type | Tier | Risk | Active |
|----|-------|------|------|------|--------|

## Submodule Detail
### sub_0X_01 — [Title]
- **Type**: [dynamic category]
- **Files**: `[1:1 paths]`
- **Role**: [one sentence]
- **Status**: [Active / flagged inactive with reason]
- **Internal dependencies**: [ids resolving to real submodules/modules]
- **External dependencies (libraries)**: [name — what for]
- **Signals**: [list]
- **Risk / Tier**: [score] / [D|S|L]
- **Related components**: [entities/services/interfaces/UI]

## Relationship Map
### Data Flow
[adapt the nodes to the real flow of the stack]
### Call Hierarchy
- [sub A] → [sub B]
### Interaction↔Logic Mapping
| Interaction component | Logic/service | Data/table |
|---|---|---|

## Coverage Verification
- Module logic files: [N] · assigned to a submodule: [N] · coverage: [%]
- Assets excluded: [N] · dead code: [N]
- Referential integrity: [OK / issues]

## Technical Notes
[patterns, risks, debt]
```

### 10. Analysis Approach

1. Read the module entry from the Phase 1 map.
2. List the module's files (`find [module-path] -type f`).
3. Inspect each logic unit (class, program, paragraph, predicate module) to understand its role and dependencies.
4. Map interaction/logic and data relationships.
5. Score risk, assign tiers, and reconcile 1:1 file coverage.
6. Feed any new discrepancy or parameter into the global records.

## Success Criteria (verify each before finishing)

- [ ] Every logic file in the module assigned 1:1 to a submodule; coverage verified.
- [ ] Each submodule has a complete graph (dependencies, signals, risk_score, tier), and internal dependency ids resolve to real ones.
- [ ] Tiers are consistent with the signals; dead code marked `active: false`.
- [ ] New discrepancies and parameters flushed to the global records without duplicating values.
- [ ] The document is a complete reference for the Phase 3 analysis.
