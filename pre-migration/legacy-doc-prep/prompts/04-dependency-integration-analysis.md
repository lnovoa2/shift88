# Prompt 4: Dependency & Integration Analysis

## Objective

- Reconstruct, from the legacy code and its artifacts, the **external and internal dependencies that condition the application's behavior**.
- Enable a later migration to (a) preserve the *logic of the calls* to third-party URLs/services in the target stack, and (b) reuse, replace or reimplement *custom/corporate libraries* as appropriate.
- Stay language/stack-agnostic.
- Run this phase **once for the whole system** (not per-module).
- Produce the dependency-centric layer that Phases 1–3 do not:
  - for each integration: the request sent (traced back to its data origin), the response received (traced forward to its functional consequences), and the business logic around it;
  - for each custom library: the API surface consumed and its reimplementation risk.
- Run two **independent tracks**, joined by one feedback edge:
  - **Track A — Integrations**: runtime calls to external systems.
  - **Track B — Custom libraries**: consumed contracts and target reuse/replacement decisions.
  - **Feedback edge (B → A only)**: if a custom lib itself performs outbound calls to external URLs/services: inject those integrations into Track A, marked as originated in that lib. Never the reverse.

## Prerequisites

- **Output language — STRICT**: write all generated text (`.md` prose and the descriptive text of `.json`) in **[OUTPUT_LANGUAGE_REPLACE]**.
- Keep JSON keys, identifiers, URLs, endpoints, symbol names and file paths untranslated.
- **Language/stack agnosticism**: work across languages/paradigms/eras.
- Treat any technology named below as illustrative; map it to the actual stack.
- Use Phase 1–3 records, when present, as inputs; never regenerate them:
  - `documentation/modules/01-modulos-plataforma-json-extracted.json` — parameter registry (`param_*`), file→module inventory, discrepancy log.
  - `documentation/modules/02-*/…-submodulos-json-extracted.json` — submodule dependency graphs (`dependencies.external`, `external_integration` signals).
  - `documentation/modules/02-*/03-*.md` — entities/tables, interfaces/entry points, integrations sections.
- **Legacy code root**: `[LEGACY_CODE_PATH]`
- **Integrations seed (non-authoritative)**: `[INTEGRATIONS_SEED_PATH]` — a human hint list; may be empty or missing.
- Never treat the integrations seed as complete or authoritative.
- **Legacy libraries root**: `[LIBS_PATH]` — under the active legacy code root; may contain source or compiled artifacts; may be empty or missing.
- **Previously migrated libraries root**: `[MIGRATED_LIBS_PATH]` — optional read-only input.
- Treat previously migrated libraries as candidate target implementations, not legacy business logic or output from this run.
- **Date**: [CURRENT_DATE_NOW]

## Critical Rules

- **No invention** (mandatory):
  - Never invent contracts, tables, endpoints, or library behavior.
  - Never assume the internal logic of a stored procedure or a compiled library whose source is not available.
  - Never turn a possibility into a fact.
  - If unknown: say so.
- **Evidence per element**: give every dependency/request/response field its `file:line` (or a stable identifier for visual/generated artifacts).
- Tag certainty with exactly one of:
  - `CONFIRMED` — direct evidence in code/artifacts.
  - `INFERRED` — probable from evidence but not directly demonstrable; state the basis.
  - `UNKNOWN` — cannot be determined with available evidence.
- **Runtime-call classification gate** (see §Method step 2): classify a candidate URL/reference as an integration only if there is a **call site that executes at runtime**.
- Never classify a string/URI that is only a namespace, import, dependency coordinate or documentation link as an integration.
- **Unavailable internals**: for a compiled library without source, or a stored procedure/external program without source: mark `BEHAVIOR_NOT_FULLY_OBSERVABLE` (libraries) / `DATABASE_LOGIC_NOT_AVAILABLE` (DB logic) and document only the **observable contract** from the consumer side.
- **Library reuse**:
  - Match a legacy library to `[MIGRATED_LIBS_PATH]` by artifact identity, version and consumed API/contract.
  - Never match on name alone; a name match alone is insufficient.
  - Record compatible, incompatible or unknown, and cite evidence.
  - Reuse a compatible migrated library rather than proposing another implementation.
  - Never treat library internals as application business logic.
- **Seed is a hint, not truth**: reconcile every seeded entry and every discovered one (see §Method step 4).
- Add integrations found by discovery even when they are absent from the seed.
- **Parameters**: cite behavior-governing constants by their `param_*` id from Phase 1.
- If you find a new parameter: note it (id + value + source) in this phase's `new_parameters` and reference it.
- Never confuse a technical reference with a functional dependency.
- Never declare a dependency irrelevant without inspecting its consumers.

## Method (mandatory order)

1. **Candidate collection**:
   - Gather integration candidates from: the seed; the Phase 2 `dependencies.external` and `external_integration` signals; and a scan of the legacy code and its config/infra.
   - Scan config/infra (properties, YAML, JSON, XML, INI, ENV, scripts, Helm, Kubernetes, Docker, Terraform, CloudFormation) for URLs, hostnames, ports, context paths, and endpoint-building concatenations.
   - If the pieces are present: reconstruct the final endpoint.
2. **Runtime-call classification gate**:
   - For each candidate, decide integration vs non-integration, with evidence.
   - Apply a **behavioral, not textual** test: an entry is an integration only when there is a call site that *executes* it at runtime.
   - Treat the lists below as **illustrative categories, not a literal match list**: two identical URLs may classify differently depending on where/how they are used (a URL inside `restTemplate.exchange(...)` is an integration; the same URL in a `taglib uri=`, `xmlns`, `import` or dependency coordinate is not).
   - **Integration** (keep): HTTP/REST client call (RestTemplate, WebClient, HttpClient, fetch, axios, curl…); SOAP stub (JAX-WS, Axis); gRPC; WebSocket; queue/topic producer/consumer; FTP/SFTP; shared-file access; Oracle/DB2/SQL-Server stored procedure or function invocation (CALL, EXEC, CallableStatement); external COBOL program `CALL`; auth/mail/signature/reporting/document services.
   - **Not an integration** (discard, but record the reason): `taglib`/`xmlns` URI, `schemaLocation` used only as namespace, `http://www.w3.org/...` namespaces, dependency-repository URLs (Maven/npm/pip) or dependency coordinates, documentation/license links, `import`/package paths.
3. **Track A per integration** — reconstruct:
   - **Request**: DTO/structure, fields, types (when inferable), required/optional, and the **origin traced backward** for each field (constant / config / user / DB table / another call), through mappers, concatenations, formatting, validations and business rules applied before sending.
   - **Response**: DTO/structure, fields used vs ignored, status/error codes, and the **consequences traced forward** (mappings, persistence, business decisions, data shown to the user, data sent onward).
   - **Business logic around it**: conditionals, validations, calculations, conversions, defaults, enrichment, special codes/states, functional exceptions, fallbacks.
   - **Operational contract when present**: auth type (never secrets), headers, query/path params, timeouts, retries, circuit breakers, error handling.
   - Never list absent operational elements.
4. **Track A reconciliation vs seed** — classify each integration:
   - `en_semilla_y_confirmada` — in seed and found in code.
   - `en_semilla_no_encontrada` — in seed, no call site found (state why).
   - `descubierta_fuera_de_semilla` — found in code, absent from seed.
5. **Track B per custom library** — for each folder under `[LIBS_PATH]`:
   - Classify origin: `OPEN_SOURCE | STANDARD | CORPORATE | CUSTOM | PROPRIETARY | UNKNOWN`.
   - Record where declared / where used.
   - Record the **API surface the legacy consumes** (methods/APIs invoked, inputs, outputs).
   - Inspect source only as needed to identify the consumed contract, compatibility and migration strategy.
   - If no source exists: mark `BEHAVIOR_NOT_FULLY_OBSERVABLE` and document the observable contract.
   - Search `[MIGRATED_LIBS_PATH]` for a compatible implementation and record its exact path and evidence, or state that none was found.
   - Assign the **reimplementation risk** for the target stack: `LOW | MEDIUM | HIGH | BLOCKER`.
   - If the lib performs outbound external calls: emit them into Track A (feedback edge), marked `origin: lib:<name>`.
6. **Databases, tables/views, stored procedures**:
   - Detect DB access (embedded SQL, ORM, DAO, query builder, dynamic SQL, JDBC/ODBC).
   - Per table/view: record operations (SELECT/INSERT/UPDATE/DELETE/MERGE), columns, filters, joins, and the consumer (use case/service/endpoint/screen/batch).
   - Per stored procedure/function: record schema, IN/OUT/INOUT params, cursors, value origins and downstream handling.
   - If the stored procedure/function source is available: document its logic.
   - If the source is not available: mark `DATABASE_LOGIC_NOT_AVAILABLE` with the observable I/O contract.
7. **Functional flow chains**:
   - For each relevant use case, assemble the end-to-end chain across layers (e.g. Screen → Controller → Service → Repository → table → DTO build → external API → response → mapper → stored proc → DB update → UI response).
   - Distinguish direct / indirect / transitive / unresolvable dependencies.
8. **Migration risk**:
   - Assign per dependency: `LOW | MEDIUM | HIGH | BLOCKER`.
   - Assign `BLOCKER` only when a required functionality cannot be reproduced faithfully without additional information (e.g. critical stored proc with no source/spec; proprietary lib whose output cannot be reproduced; external API with no contract and no observable examples; required data whose model is unknown).
   - Never assign `BLOCKER` for extra work alone.

## Output Format

- Create the folder `documentation/modules/04-dependencies/`.
- Create both files below under it with the Write tool.

### `04-dependencies.md`

```markdown
# Dependency & Integration Analysis

**Date**: [CURRENT_DATE_NOW] | **Legacy root**: `[LEGACY_CODE_PATH]` | **Seed**: `[INTEGRATIONS_SEED_PATH]` (non-authoritative) | **Legacy libs**: `[LIBS_PATH]` | **Migrated libs**: `[MIGRATED_LIBS_PATH]`

## 1. Executive Summary
- Integrations: [N] ([X] confirmed, [Y] inferred). Reconciliation: [in-seed-and-found] / [in-seed-not-found] / [discovered-outside-seed].
- Custom libraries: [N] ([by origin]). DB objects: [T tables/views, P procedures]. Blockers: [N].

## 2. Dependency Matrix
| Type | Dependency | Origin | Target | Request | Response | Associated logic | Evidence (file:line) | State (CONFIRMED/INFERRED/UNKNOWN) |
|------|-----------|--------|--------|---------|----------|------------------|----------------------|-------------------------------------|
> `Type` ∈ EXTERNAL_API, INTERNAL_API, DATABASE, STORED_PROCEDURE, DATABASE_FUNCTION, TABLE, VIEW, CUSTOM_LIBRARY, CORPORATE_LIBRARY, FILE_SYSTEM, FTP, MESSAGE_QUEUE, EVENT, CLOUD_SERVICE, AUTH_PROVIDER, OTHER

## 3. Integration Matrix (Track A)
| System | Endpoint | Method | Request | Request origin | Response | Response use | Auth | Origin (code/lib) | Seed reconciliation | Evidence | State |
|--------|----------|--------|---------|----------------|----------|--------------|------|-------------------|---------------------|----------|-------|

### 3.x Integration detail: [System]
- **Call site**: [file:line] · **Protocol/Method**: [...] · **State**: [CONFIRMED/INFERRED/UNKNOWN]
- **Request**: [fields + backward origin per field]
- **Response**: [fields used/ignored + forward consequences]
- **Business logic around it**: [rules/validations/decisions]
- **Operational contract**: [auth/headers/timeouts/retries/CB — only those present]

## 4. Database Matrix
| Object | Type (table/view/proc/func) | Operation | Fields/Params | Consumer | Functionality | Evidence |
|--------|-----------------------------|-----------|---------------|----------|---------------|----------|

## 5. Custom Libraries (Track B)
### [lib-name] — Origin: [OPEN_SOURCE/STANDARD/CORPORATE/CUSTOM/PROPRIETARY/UNKNOWN]
- **Declared / used in**: [paths]
- **Consumed API surface**: [methods invoked → inputs → outputs]
- **Internal logic**: [summary if source available, else `BEHAVIOR_NOT_FULLY_OBSERVABLE`]
- **Migrated library match**: [exact path, coordinate/version, API compatibility and evidence; or none/unknown]
- **Outbound calls (→ Track A)**: [list or none]
- **Reimplementation risk**: [LOW/MEDIUM/HIGH/BLOCKER] — [why]

## 6. Functional Flow Chains
- **[Use case]**: [Node → Node → … → Node]  · dependency kinds: [direct/indirect/transitive/unresolvable]

## 7. UNRESOLVED_DEPENDENCIES
For each: what is missing and which behavior it prevents from being reconstructed.
- [item] — missing: [...] — blocks: [...]

## 8. Migration Risk
| Dependency | Risk (LOW/MEDIUM/HIGH/BLOCKER) | Reason | Info to request from client |
|-----------|--------------------------------|--------|------------------------------|

## 9. Notes
- New parameters found: [param_* id + value + source] or "none".
- Assumptions (only what is not derivable from any file) vs. discrepancies, kept separate.
```

### `04-dependencies-json-extracted.json`

```json
{
  "metadata": {"analysis_date": "[CURRENT_DATE_NOW]", "version": "1.0", "seed_authoritative": false},
  "integrations": [
    {"id": "int_01", "system": "", "type": "EXTERNAL_API", "endpoint": "", "protocol": "", "call_site": "file:line",
     "request": {"fields": [], "origin_trace": []}, "response": {"fields_used": [], "consequences": []},
     "business_logic": [], "auth": "", "operational": {"timeouts": null, "retries": null, "circuit_breaker": null},
     "origin": "code|lib:<name>", "seed_reconciliation": "en_semilla_y_confirmada|en_semilla_no_encontrada|descubierta_fuera_de_semilla",
     "evidence": "file:line", "state": "CONFIRMED|INFERRED|UNKNOWN", "migration_risk": "LOW|MEDIUM|HIGH|BLOCKER"}
  ],
  "libraries": [
    {"id": "lib_01", "name": "", "origin_class": "CUSTOM", "declared_in": [], "used_in": [],
     "api_surface": [], "source_available": true, "behavior_not_fully_observable": false,
     "migrated_match": {"path": null, "coordinate": null, "compatibility": "COMPATIBLE|INCOMPATIBLE|UNKNOWN|NOT_FOUND", "evidence": null},
     "outbound_integrations": [], "reimplementation_risk": "LOW|MEDIUM|HIGH|BLOCKER", "evidence": "file:line", "state": "CONFIRMED"}
  ],
  "database": [
    {"id": "db_01", "object": "", "object_type": "TABLE|VIEW|STORED_PROCEDURE|FUNCTION", "operations": [],
     "fields_or_params": [], "consumer": "", "logic_available": true, "evidence": "file:line", "state": "CONFIRMED"}
  ],
  "flow_chains": [{"use_case": "", "chain": [], "dependency_kinds": []}],
  "unresolved_dependencies": [{"item": "", "missing": "", "blocks": ""}],
  "new_parameters": [{"id": "param_", "value": "", "source": "file:line"}]
}
```

## Execution Guidelines

1. Read Phase 1–3 records and the seed; collect candidates.
2. Apply the runtime-call classification gate; keep integrations, record discarded reasons.
3. Reconstruct request (backward) and response (forward) per integration; capture surrounding logic.
4. Analyze libraries; inject their outbound calls into Track A.
5. Map DB objects/procedures and functional flow chains.
6. Reconcile against the seed; assign migration risk; list unresolved dependencies.
7. Write both output files; keep evidence and certainty tags on every element.

## Success Criteria (verify each before finishing)

- [ ] Every integration has a call site and a certainty tag; no namespace/import/repo URL is misclassified as an integration.
- [ ] Requests traced back to data origin and responses traced forward to functional consequences, as far as the code allows.
- [ ] Custom libraries classified by origin with reimplementation risk; unavailable internals marked, not invented.
- [ ] Seed reconciled in three states; discovery beyond the seed included.
- [ ] Stored procedures/functions documented with I/O contract; missing logic marked `DATABASE_LOGIC_NOT_AVAILABLE`.
- [ ] Consolidated matrices, `UNRESOLVED_DEPENDENCIES`, and per-dependency migration risk present; `BLOCKER` reserved for genuinely non-reproducible behavior.
- [ ] Nothing invented; assumptions separated from facts.
