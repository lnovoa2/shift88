# Prompt 3: Submodule Functional Specification

## Objective

- Document a single submodule from Phase 2: describe **what** the system does and **why**.
- Describe the **how** whenever it is needed to reproduce exact behavior (algorithms, precision/rounding rules, validation logic).
- Produce a **migration contract**, not only a descriptive write-up: the observable invariants the reimplementation must preserve, each paired with an executable oracle and with the target-stack decisions it forces.
- Treat that contract as what turns the documentation into a reliable base for a specification-driven migration.
- Keep the write-up within a reference budget that follows the submodule's tier (see "Depth by Tier").
- Never drop a rule, validation or exception path just to fit a size target.

## Prerequisites

- Phase 1 map: `/documentation/modules/01-modulos-plataforma-json-extracted.json` and `01-modulos-plataforma.md`.
- Phase 2 for the parent module: `/documentation/modules/02-[MODULE_NAME_REPLACE]/02-[MODULE_NAME_REPLACE]-submodulos-json-extracted.json` and `02-[MODULE_NAME_REPLACE].md`.
- Read this submodule's `tier`, `signals`, `files` and `dependencies` from the Phase 2 records.
- Treat the parameter registry (Phase 1 JSON → `parameters`) as the **single source of truth** for constants: reference `param_*` ids instead of restating values.
- **Extend** the discrepancy log (Phase 1 JSON → `discrepancies`) here.
- **Output language — STRICT**: write all generated text in **[OUTPUT_LANGUAGE_REPLACE]**; keep identifiers untranslated.
- **Language/stack agnosticism**: work across languages/paradigms/eras.
- Treat the Backend/Frontend/Data labels below as illustrative for common web/OOP stacks; use the equivalent categories of the actual stack.
- Apply deep analysis only to the system's own logic; for external libraries document only the integration point.
- **Module**: [MODULE_NAME_REPLACE] · **Submodule**: [SUBMODULE_NAME_REPLACE]

## Depth by Tier (depth proportional to risk)

- Read the submodule's `tier` from the Phase 2 JSON and size the analysis accordingly:
  - **Tier D** — full document: every section, an exhaustive migration contract (all invariants + oracles), all flows, validations and exception paths. Reference ~1500 lines, extendable up to ~2250 when real complexity requires it.
  - **Tier S** — full sections but focused on the main rules and flows; a migration contract for the key invariants. Reference ~600–900 lines.
  - **Tier L** — minimal: purpose, location, and why its risk is low (passthrough/constants/dead code). Reference < 200 lines.
- If a Tier L submodule is dead code: document it as inactive and write no contract.

## Critical Rules

- **Structure compliance**: follow exactly the sections in "Output Format".
- Never add your own sections or reorder them.
- **No invention**: document only what exists.
- Give every rule/flow/field its **Source** (`file:line`).
- If a visual/generated artifact has no meaningful line (BMS maps, DFM/Delphi forms, `.fmb`): use the screen/form identifier plus its container file as the source.
- **Resolve, do not defer**: if something is derivable by reading the code (definitions, callers, related files, defaults), it is not an assumption — read it.
- Put under "Assumptions" only what is not derivable from any file.
- Never present an inference with the certainty of a verified fact.
- **Discrepancies**: record confirmed inconsistencies (cross-layer, cross-submodule, code-vs-comment) in the discrepancy section **and** append them to the global discrepancy log.
- Never silently merge discrepancies.
- **Parameters**: cite values by their `param_*` id.
- If you find a new parameter: add it to the registry and reference it by id.

## Documentation Requirements

1. **Components**:
   - Document purpose, key business logic, data handled, integration points.
   - For screen/UI components (any technology): document the triggering events (click, field exit, function key, timeout, auto-refresh), the logic each invokes, and the resulting effect (data/state change, navigation), with source.
   - For screens with conditional navigation: document the transition condition, destination, entry mode, and carried-over context.
2. **Business logic**:
   - Document rules and validations with source.
   - State which layer each validation lives in (UI/backend/both); flag any cross-layer divergence as a confirmed discrepancy.
   - Document full workflows (no artificial step cap).
   - Document calculations/algorithms with exact precision/rounding and date/number/locale formatting.
   - Document authorization rules and data/configuration-driven rules.
   - Flag any unreachable/deprecated/disabled path as inactive.
3. **Data & interfaces**:
   - Document main entities with all behavior-relevant fields.
   - Document entry points appropriate to the stack (REST/SOAP endpoint, terminal transaction, invoked subroutine/program, queue consumer, scheduled job) with I/O structure.
   - Document critical data relationships.
4. **Integration & configuration**:
   - Document internal/external integrations (purpose only).
   - Document configuration properties affecting behavior.
   - Document the error-handling approach.
5. **Migration contract**:
   - Document the observable invariants the port must preserve, each with an executable oracle and its target-stack decision points (see §9 of the Output Format).

## Output Format

- Create `03-[SUBMODULE_NAME_REPLACE].md` in `/documentation/modules/02-[MODULE_NAME_REPLACE]` with the Write tool, using this structure:

```markdown
# Functional Specification: [SUBMODULE_NAME_REPLACE]

**Parent module**: [Name] | **id**: [sub_0X_0Y] | **Tier**: [D|S|L] | **Risk**: [score] | **Date**: [Date]

## 1. Executive Summary
- **Purpose**: [short description]
- **Key functionality**: [3–5 points]
- **Users/actors**: [roles with access]
- **Files**: [this submodule's 1:1 paths]

## 2. Business Logic

### Key Processes
**[Process 1]** — **Source**: [file:line]
> *Domain intent*: [one sentence — the business need this process serves, not how]
1. [Step 1]
2. [Step 2]

### Critical Validations
| Field | Validation | Layer (UI/Backend/Both) | Exact code/message | Parameter (param_*) | Source |
|-------|------------|--------------------------|--------------------|---------------------|--------|

> A rule validated in two layers with different criteria is a **confirmed** discrepancy (section 8) — record it, do not unify it.

### Data/Configuration-Driven Rules
| Rule | Origin (table/parameter) | Parameter (param_*) | Effect on behavior |
|------|---------------------------|---------------------|--------------------|

## 3. Components
*(Backend/Frontend/Data are a starting point; add/rename/split tables to match the real code — e.g. "Rules Engine", "Batch Jobs", "Reporting Layer".)*

### Backend / Logic
| Component | Purpose | Key responsibilities | Source |
|-----------|---------|----------------------|--------|

### Frontend / Interaction
| Component | Purpose | Available actions | Source/Identifier |
|-----------|---------|-------------------|-------------------|

#### Events and Invoked Logic
*(any screen technology: web click/submit, form event in VB/Delphi, function key or field exit in a terminal, session timeout, auto-refresh)*
| Event (trigger) | Type | Order | Invoked logic | Effect/Result | Source |
|-----------------|------|-------|---------------|---------------|--------|

### Data
| Entity | Purpose | Main fields | Type/Constraints | Source |
|--------|---------|-------------|-------------------|--------|

## 4. Interfaces and Entry Points
*(use the row that fits the stack: REST/SOAP endpoint, terminal transaction, invoked subroutine/program, queue consumer, scheduled batch job)*
| Type | Identifier | Purpose | Auth/Access control | Source |
|------|-----------|---------|---------------------|--------|

**Input/Output — example**:
// Input
{"field": "value"}
// Output
{"status": "success", "data": {}}

## 5. Data Flows

### Main Flow: [Name]
[Actor] → [Action] → Validation → Processing → [Persistence] → Response
**Steps**: [3–5 points]

### Screen Navigation
*(only if the submodule has screens with conditional transitions; omit otherwise)*
| Transition condition | Destination screen | Entry mode | Carried context/data |
|----------------------|--------------------|-----------|----------------------|

### Error Handling
| Error | Cause | Action | Exact code/message | Source |
|-------|-------|--------|--------------------|--------|

## 6. Integrations
### Internal
- [sub_0X_0Y / mod_0Z]: [purpose] — [data exchanged]  *(the id must resolve to a real one)*
### External
- [System/library]: [purpose] — [authentication/integration point]

## 7. Configuration
| Property | Parameter (param_*) | Purpose | Default |
|----------|---------------------|---------|---------|

## 8. Summary
- **Components**: [X backend, X frontend, X data]
- **Interfaces/entry points**: [X]
- **Business rules**: [X] ([X] code-based, [X] data/configuration-based)
- **Integrations**: [X internal, X external]

### Assumptions and Points of Uncertainty
- [Only what is NOT derivable from any file. If none: "None: everything documented is verified directly in the code".]

### Detected Discrepancies
- [**Confirmed** internal inconsistencies, with both behaviors and sources. Each must also exist as an entry in the global discrepancy log. If none: "None detected".]

## 9. Migration Contract
*(The SDD core. For tier L this may reduce to "no critical invariants: [reason]".)*

### 9.1 Invariants and Oracles
Every observable property the reimplementation MUST preserve, with an executable check (input → expected output).
| # | Invariant (what must be preserved) | Exact rule/algorithm/value | Parameter (param_*) | Oracle (input → expected output) | Source |
|---|------------------------------------|----------------------------|---------------------|----------------------------------|--------|
| I1 | [e.g. percentage never exceeds 100] | [literal formula/rounding] | [param_id] | [concrete input → concrete output] | [file:line] |

### 9.2 Target-Stack Decision Points
Behaviors tied to the source platform that require an **explicit decision** when porting (not an automatic translation): numeric/floating-point precision, collection ordering, date/time/locale semantics, concurrency/shared resources, character encoding, overflow behavior, etc.
| Decision point | Original behavior (with source) | Risk if translated naively | Affected invariant |
|----------------|----------------------------------|----------------------------|--------------------|

---
**Note**: depth follows the tier (D ~1500, extendable +50%; S ~600–900; L < 200). Never cut rules/validations/exceptions to fit the budget.
```

- Treat the §9.1 invariant tables across all submodules as, together, the platform's parity matrix (rule → source → oracle → test).
- Keep the §9.1 columns stable so the tables can be concatenated into a single machine-checkable matrix without rework.

## Execution Guidelines

1. Read the Phase 1 and 2 records and this submodule's tier; size the depth.
2. Inspect the submodule's files; document rules, flows and algorithms with source.
3. Derive the observable invariants and write a concrete executable oracle for each.
4. Identify the target-stack decision points tied to each sensitive invariant.
5. Flush new discrepancies and parameters to the global records.

## Success Criteria (verify each before finishing)

- [ ] All critical functionality documented with source, no gaps introduced for brevity.
- [ ] Screen event logic and conditional navigation captured with the same traceability rigor as backend rules.
- [ ] Validation layer (UI/Backend/Both) identified per rule; cross-layer divergences recorded as confirmed facts.
- [ ] Assumptions kept separate from discrepancies and never presented with the certainty of a verified fact.
- [ ] **Migration contract present** (per tier): invariants with executable oracles and target-stack decision points.
- [ ] Parameters cited by `param_*`; internal dependency ids resolve.
- [ ] Clear format, without sacrificing completeness for conciseness.
