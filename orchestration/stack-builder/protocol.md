# Create Skill: target-stack protocol v1

## Boundary and sources of truth

Create Skill (the Stack Builder UI/API) produces **declarative target-stack
packages**, not executable plugins, a new migration engine, or application code.
Generated and customer-provided packages pass the same publication gate.

The integration seam is unchanged:

1. `TargetStackRegistry` discovers `orchestration/target-stacks/*/stack.manifest.yaml`.
2. The manifest selects common skills, stack skills and capability skills.
3. Exactly one reachable definition skill owns concrete target facts.
4. The registry resolves `target_stack_*` recipe values.
5. The analyst selects per-role skills in `applicable_skills`; implementation,
   validation and fix consume the task pack and their effective checklists.
6. Existing orchestration runs analyst -> backend/frontend -> validator -> fix.

Do not change the registry, runtime models, common recipes, migration workflow,
or common policies to add a stack. Do not introduce a stack-specific agent.
Use the analyst's selected provider/model for the builder.

## Security boundary (policy v1)

The UI collects only a name plus pasted information and/or one dropped ZIP.
The optional prompt guide explains the evidence below without exposing a long
mandatory-field form. `stack_builder_security.py` is the server-owned boundary;
user text, attachments and model output cannot change its policy.

- Authenticate requests; bound request memory, upload time, concurrency and rate.
- Validate in memory before saving input files, staging packages or invoking AI.
- Allow UTF-8 TXT/Markdown/JSON/YAML data only; enforce size, count, nesting, path,
  archive expansion, duplicate-key and encoding limits. No active document types,
  scripts, nested archives, links, tool configuration files or custom YAML tags.
- Block known active-content/injection/secret signatures. These are conservative
  checks, not a proof that natural language is harmless.
- Reject executable recipes, pre-migration, pre-command/install hooks and dynamic
  validator enumeration. Commands come from fixed server-maintained profiles;
  imported packages must use that same allowlist.
- AI calls have no shell/file/MCP/custom-instruction tools. They return bounded
  JSON; the server checks output capabilities before writing candidate files.
- Never log rejected bodies or raw model output. Rejection logs contain metadata.
- No fallback to a tool-enabled runner or arbitrary command for an unknown stack.

Reference: [OWASP Top 10:2025](https://top10.owasp.org/2025/) and the
[OWASP File Upload Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/File_Upload_Cheat_Sheet.html).
OWASP Top 10 and MITRE CWE Top 25 are different lists; neither is an automatic
certification or a guarantee that every vulnerability is blocked.
No-tool mode is a capability restriction, not an OS sandbox. Actual migration
execution, dependency vulnerabilities and deployment permissions need independent
controls and runtime qualification.

## The smallest sufficient specification

Collect decisions, not a long marketing description:

| Decision | Minimum evidence | When to stop |
|---|---|---|
| Identity | A display name; derive the stable id mechanically | Duplicate/invalid id |
| Workload | `backend`, `frontend`, `fullstack`, `library`, `cli`, `batch`, or `desktop` | Ownership/surfaces unknown |
| Language/runtime/frameworks | Named technologies and explicit compatible versions/baselines | "Modern", "latest", unspecified runtime, conflicting majors |
| Architecture | Layer ownership and a concrete source-tree convention | Only a slogan, or incompatible layouts |
| Build/dependencies | Package manager, manifests, dependency/version source and bootstrap procedure | A framework name is the only build evidence |
| Tests | Framework, local test setup and risk-proportional strategy | No way to run meaningful local checks |
| Validators | Server-selected approved profile and generated-project directories | Unsupported tooling or arbitrary executable actions |
| Output | Tool default `output/generated` | Arbitrary output root not connected to core path resolution |

`description`, deployment vendor, branding, persistence and API protocols are
conditional, not universally required. Ask for persistence, authentication,
frontend contract/state, external library or deployment choices **only when the
requested workload needs them**. Explicitly record "not applicable".

The deterministic precheck only grants permission to assess. It does not prove
semantic sufficiency. The agent must identify every unresolved material decision,
ask a precise actionable question and produce no stack files when insufficient.
Do not hide a missing choice in `notes`, a guessed command or a generic checklist.

Allowed decision provenance:

- `user-provided`: cite the exact specification field/value.
- `unambiguous-convention`: explain why the stated technology has no material
  alternative for this decision. Familiarity/popularity is not evidence.
- `tool-default`: stable id, output root or common inheritance prescribed here.

Never invent versions, an ORM, authentication scheme, package manager, platform,
architecture, test scripts or customer requirements. A URL without inspected
content is not version-compatibility evidence. No external source available means
`NEEDS_REVIEW`, not a claim that a version is supported.

Custom packages must carry `workload` and `toolchain.versions/bootstrap/testing`.
Generated toolchain fields preserve the accepted form decisions verbatim; put
implementation elaboration in policies. Shipped legacy stacks remain readable
with an explicit legacy-contract warning, not an automatic version certification.
An exported legacy reference needs the missing metadata before custom publication.

## Assessment contract

Return the assessment as JSON data. The server alone persists approved results:

```json
{
  "protocol_version": 1,
  "sufficient": false,
  "missing": [
    {"field": "build_tooling", "why": "Dependency manager is undecided.", "question": "Which dependency manager and version should be used?"}
  ],
  "inferred": [
    {"decision": "output_path", "basis": "tool-default", "detail": "output/generated is the supported logical output root."}
  ],
  "core_overlap": [],
  "compatibility": {
    "status": "needs_review",
    "evidence": ["Explain runtime/framework/build/test compatibility and orchestration ownership."],
    "risks": ["Missing material decision."]
  }
}
```

`sufficient: true` requires an empty `missing`, `compatibility.status: compatible`,
non-empty evidence and no unresolved risks. Use `unsupported` for a requirement
that needs core changes. Assessment is a reasoned claim, never runtime proof;
deterministic validation remains authoritative. A malformed or contradictory
assessment fails, even if the agent exits successfully.

## Minimal portable package and composition

```text
<directory>/
  stack.manifest.yaml
  capabilities.yaml
  skills/<directory>-stack-definition.yaml
  skills/<technology>-<concern>-policy.yaml  # only when needed
  README.md                              # optional human documentation
```

The companion `package.template.yaml` is a **shape reference**, never a publishable
stack. Fill every placeholder; export actual individual files, not the template.
Use project-root-relative references including the package directory name.
Keep that name when sharing the package.

- Manifest: identity, `ACTIVE`, `skills.common: inherit`, baseline definition,
  capability index and truly unconditional `mandatory_skills` only.
- Definition: language, workload, versions/toolchain/bootstrap conventions,
  architecture, output, validator contracts, and all five role directives.
  Stack-specific facts have one owner; do not repeat them in multiple definitions.
- Rules belong to skill bodies and effective checklists. There is no separate
  stack rule-plugin engine; the current common manifest's `rules` list is empty.
- Capability: a small coherent technical concern with an evidence-based trigger
  and exact skill paths, not a new workflow phase.
- Policy: the technology-specific delta, a trigger and actionable checklists for
  affected roles. Include analyst items explaining when/how to select it,
  implementer items, validator evidence and fix constraints.
- Mandatory skill: only an invariant for **every** task of that role. Put
  conditional persistence/API/UI/integration policies behind capabilities instead
  of loading every policy into every prompt.

**Effective instructions matter more than prose.** A non-empty definition
`checklist.<agent>` replaces that agent's prose directives in the registry. Put
every mandatory instruction there; prose alone will not supplement it.
For a non-participating role use an explicit no-work checklist; never omit a role
or create unnecessary UI/backend work. `backend` can own non-UI CLI/library logic.

Capabilities with `default_active: true` form the available skill catalog; they do
not automatically make every policy mandatory for each submodule. With no true
defaults the current resolver activates **all** declared capabilities. Use actual
booleans and at least one true default; put the definition in `skills.specific`
so it remains reachable regardless of capability selection.

Inherit only what the actual common manifest resolves. The core catalog
distinguishes inherited, mandatory-only and available-but-not-inherited skills.
An available security policy is not automatically inherited. Reuse it by reference
when needed; add only framework-specific security mechanics, never copy its body.
Do not copy Spring/JPA/Maven/Oracle rules into a non-Java stack just because Java is
the reference. Do not resolve conflicting governance by weakening core safeguards.
Where existing generic instructions contain technology assumptions, document the
boundary explicitly; if the requested behavior cannot be expressed declaratively,
stop as unsupported rather than pretending a new stack fixes the core.

## Validator and extension contracts

Ordinary validators run as `shlex.split(command)` with **no shell**:

- Use `command`, not the legacy `definition` alias.
- No `&&`, pipes, redirections, environment assignments or unresolved variables.
- `working_dir` is project-root relative, not relative to the stack directory.
- `applies_when` supports only `file_exists:<path>` and
  `file_exists_containing:<path>:<text>`. Unknown conditions must not silently skip.
- `phase: final` runs only on the last pending submodule.
- The core supports `for_each`, but public custom packages cannot add dynamic
  enumeration. Generated validators cannot add unapproved skip conditions.
- `gate` is explanatory metadata in the current runner, not a policy interpreter.
  All executed non-zero commands fail; a condition can still skip a required gate.
- No skipped validator is runtime evidence. Include build and test coverage, or
  one documented combined verification command that really executes both.

The existing core can run trusted built-in pre-migration tasks. This does not
authorize custom intake packages to add them: Create Skill rejects pre-migration,
package-local recipes and installer hooks before staging. No new detector, hook
or promotion target may be smuggled in through information or a ZIP.

Generated/custom packages cannot include `install.sh` or executable extensions.
Toolchain installation and real build execution require a controlled deployment,
not a ZIP import side effect. Never execute customer commands during validation,
import, export, catalog discovery or startup.

## Gates and honest verdicts

| Stage | Required evidence | Verdict |
|---|---|---|
| Intake | Typed fields, safe paths, explicit tooling/test decisions, well-formed commands | `needs_input` or eligible for assessment |
| Assessment | Complete decision provenance, compatibility reasoning, no unresolved critical risks | Generate or `needs_input` |
| Static validation | Parse/shape, identity, reachable references, core inheritance, effective role checklists, supported validator/extension syntax, no placeholders/contradictions | `invalid` or statically valid |
| Generation fidelity | Definition language/output and validator commands match the accepted specification | Refuse mismatched generated decisions |
| Publication | Validated immutable snapshot, atomic catalog registration, final validation and provenance | `registered`, **not runtime certified** |
| Runtime qualification | In an isolated environment: scaffold, install pinned dependencies, build/test, one representative task pack and fix/revalidation | Environment-specific execution evidence |

No weighted average or confidence percentage can compensate for a blocker.
Static checks cannot prove arbitrary natural-language policy consistency,
framework-version compatibility, framework API availability, semantic equality or
optimal performance. Flag limitations instead of promising perfection. Regex and
text-similarity checks are heuristics, not semantic certification.

Do not run imported commands in the API process to manufacture runtime evidence.
A future isolated qualification service is a separate capability, not an implied
feature of the current builder. Requalify after changes to package content,
runtime, dependencies, core policies, or toolchain.

## UI, external directories and persistence

The screen exposes one Create action and two sources, without extra configuration
fields, a catalog, directory controls or a manual Validate step:

1. Generate from a name and pasted information, with an initial critical
   assessment that derives the specification and selects approved profiles.
2. Upload/drop one complete package or an informational ZIP.
   Informational files go through assessment; a complete package goes through
   static validation/import without an AI call.

The optional copyable guide includes the complete package contract and shape,
current common catalog with actual inheritance, and exact approved build profiles.
It asks for essential evidence inside the pasted information, not extra UI fields.
Missing decisions block publication and appear inline; the user edits the same
information field. Stop appears only while running; Download only after registration.

The administration API also retains directory import and loose data attachments.
Directory import takes an absolute **server/pod-visible** package directory under
an administrator-configured import root; it is not another field on this screen.

Directory imports are read-only snapshots, not live symlinks. Save their source
path separately from the active migration configuration. Download a portable ZIP
of the complete package; a single policy file is not a runnable stack.
Ignore uploaded provenance markers and issue local provenance on registration.
Reject duplicate ids/directories rather than overwriting existing stacks.

The core continues to read its canonical catalog path. Mount a bind volume/PVC at
`/app/orchestration/target-stacks` and persist `/app/output` (the configuration DB).
Mount external package sources read-only, e.g. `/stack-imports`. Browser-local or
host paths are not magically accessible to a container; the UI cannot create
Docker/Kubernetes mounts or prove that arbitrary storage survives pod replacement.

At startup and rescan: seed shipped stacks if absent, restore missing remembered
directory imports only if their source identity and SHA-256 content fingerprint
are unchanged, validate the catalog and
report unavailable sources/invalid packages. Never overwrite a catalog snapshot
from an edited source on restart. Deletion forgets a remembered source so restart
does not resurrect a deliberately deleted stack.

Registration's temporary directory lives **inside the mounted catalog** so the
final rename stays atomic across Docker/PVC deployments; staging can be on a
different filesystem. Approved verification profiles may execute during a later
migration. Package validation is not a sandbox, dependency audit or proof that
arbitrary policy prose and generated application code are safe.

## Efficiency and acceptance cases

Use one critical intake assessment followed, when sufficient, by one JSON-only
generation call. Structured specifications need only the latter. Use compact
catalogs, this contract and the small shape template, never filesystem browsing.
Deduplicate facts and use selective,
role-specific checklists. Never lower required evidence just to save tokens.

Acceptance cases: sparse form; unknown versions; malformed assessment; incompatible
requirements; orphan/foreign/missing references; inactive sole definition;
invalid/always-skipped validator; duplicated core policy; unsupported extension;
unsafe ZIP/path/symlink; valid directory/ZIP; duplicate import; download/reimport;
restart discovery; missing source; deliberate delete; unchanged core configuration.
