<!--
Sync Impact Report:
- Version change: 1.9.0 → 1.10.0 (a new transformer is justified by 2+
  handlers doing a similar operation; CO-013 no longer asks for 4+ across
  2+ providers)
- Earlier: 1.8.0 → 1.9.0 (the full diagram is a complete record of
  what is deployed)
- Modified principles:
  - IV. Dynamic Parsing & Accuracy — the full diagram MUST show every
    resource; clutter is reduced by grouping, never by hiding. Only the
    simplified diagram may omit, fold or count resources.
- Added standards:
  - QR-007 — repeated resource types are grouped into their own box with
    one arrow between boxes, generic across resource types.
- Removed sections: None
- Templates status:
  ✅ AGENTS.md Resource Handlers section points to QR-007
- Follow-up TODOs: None

Previous report (1.7.0 → 1.8.0): TerraVision became AI-first (Mission and
Audience, AI-001 to AI-006; principles I and VIII; AG-001, AG-005).
-->

# TerraVision Constitution

## Mission and Audience

TerraVision is **AI-first**. Its primary users are AI assistants (Claude, Codex, Gemini, Copilot and others) and the people working through them: someone asks for a cloud architecture diagram in plain words, and the assistant uses TerraVision to draw an accurate one with the official provider icons. Its second audience is DevOps engineers who keep diagrams current from Terraform in CI/CD. People using the CLI directly remain supported, but are no longer the audience the project is shaped around.

Everything in the repository therefore serves an assistant's ability to **discover** TerraVision, **set it up**, and **use it correctly without a human filling the gaps**: the README, the docs site, `llms.txt`, the agent skill, the MCP server's tools and instructions, examples, error messages and warnings.

### AI-First Standards

- **AI-001**: The README and the docs home MUST lead with using TerraVision from an AI assistant. Their setup instructions MUST take a first-time user on Windows, macOS or Linux from nothing to a working diagram: every prerequisite, with the exact command for each OS.
- **AI-002**: Every user-facing capability MUST be reachable by an assistant: through the MCP tools, and described in the agent skill and the graph format spec. Every docs page MUST be listed in `llms.txt`.
- **AI-003**: Errors and warnings MUST say what to do next, in terms an assistant can act on: the exact install command, the corrected type name, the node or arrow at fault. A message that only says what failed is incomplete.
- **AI-004**: Guidance the model needs at the moment it acts belongs in the tool result (warnings, `next_step`), not only in instructions or docs, which a model may not re-read at that moment.
- **AI-005**: Content that exists in more than one place for different readers (the skill's references and the docs, the validator's rules and the renderer's config, logo copies, plugin pins) MUST be kept identical by a test.
- **AI-006**: The next useful step MUST be offered, never taken unasked: after a diagram, the flow or the Terraform; after the Terraform, keeping the diagram current in CI. One line each, acted on only after the user says yes.

**Rationale**: Most people will meet TerraVision through an assistant that found it for them, not through its README. An assistant cannot ask a maintainer what an ambiguous doc meant, so anything left implicit becomes a wrong diagram or a dead end. Treating the assistant as the reader makes the project better for people too: complete setup steps, precise errors and offers of the natural next step help everyone.

## Core Principles

### I. Code as Source of Truth

The infrastructure code (Terraform) is the authoritative source of truth for architecture diagrams. Architecture diagrams MUST be generated from code (via `terraform plan` output), not from deployed state files, and not manually drawn. Machine-generated diagrams maintain accuracy by dynamically parsing actual infrastructure definitions and resolving conditionals, variables, counts, and for_each expressions through the Terraform evaluation engine.

**Why plan, not state**:

- **State is a snapshot of yesterday's deployment; plan is the semantic content of the code today.** A new feature branch with 50 new resources would show 0 in state but all 50 in plan. A half-deployed environment would show partial reality in state. A `count = var.enable_feature ? N : 0` block in state only reflects the last-applied value.
- **Variant rendering requires plan.** `--varfile prod.tfvars` vs `--varfile dev.tfvars` vs `--varfile dr.tfvars` produces fundamentally different architectures from the same code. State is one snapshot of one workspace at one point in time and cannot be pivoted to show "what would dev look like with this same code."
- **Pre-deployment review requires plan.** `terravision draw` against a feature branch shows the architecture impact before merging. Greenfield projects that have never been applied have no state but have valid plan output.
- **Conditional logic resolution requires plan.** `count`, `for_each`, `dynamic` blocks, and ternary expressions are evaluated by Terraform's plan engine. State is the *result* of evaluation, not the evaluation itself.
- **Plan outputs are CI-friendly.** `terraform plan -out=tfplan.bin && terraform show -json tfplan.bin > plan.json` already runs in most pipelines. TerraVision can consume that artifact via `--planfile` with zero new infrastructure or permissions.

State files MAY be used as an *optional enrichment overlay* to populate `(known after apply)` values in detailed metadata views (e.g., the interactive HTML sidebar), but MUST NOT be used as the primary or sole input source for diagram structure. When state-file enrichment is used, sensitive attributes MUST be redacted by default.

**Designs before code**: A system that does not exist yet has no Terraform to plan. Its diagram MAY start as a TerraVision graph (`.tvg.json`), written by a person or an assistant from a description and drawn exactly as written, with no inference or transformation. This is a design, not documentation of deployed infrastructure. Once Terraform exists for it, the Terraform is the source of truth, and diagrams of it MUST be generated from `terraform plan` as above, carrying the design's annotations over in `terravision.yml`. The intended lifecycle is design → Terraform → diagrams kept current from the code in CI/CD.

**Rationale**: Manual diagrams become outdated immediately after deployment. State-based diagrams document yesterday's deployment, not today's code. By treating code as truth and using `terraform plan` as the authoritative input, TerraVision shows what the code defines, supports multi-environment variants, works on undeployed branches, and accurately reflects conditional logic — all things state files cannot do.

### II. Client-Side Security & Privacy

TerraVision itself MUST NOT require cloud credentials, API access, or intrusive cloud resources. The TerraVision binary parses files (Terraform source, plan JSON, graph DOT) and renders diagrams. It does not authenticate to cloud providers, does not call cloud APIs, and does not write or read remote state.

Cloud API access happens only when TerraVision invokes Terraform as a subprocess to generate a plan from raw `.tf` files. In that mode, **Terraform — not TerraVision — is the component that needs credentials**, because Terraform's plan engine calls provider APIs to authenticate, look up data sources, and resolve computed values. TerraVision is a downstream consumer of plan output.

**Two operating modes:**

1. **Plan-from-source mode** (`terravision draw --source ./path-to-your-terraform`): TerraVision invokes Terraform, which calls cloud APIs to produce a plan. Cloud credentials are required by Terraform but never accessed or stored by TerraVision itself.
2. **Pre-generated plan mode** (`terravision draw --planfile plan.json --graphfile graph.dot --source ./path-to-your-terraform`): TerraVision consumes plan and graph files generated upstream (typically in a CI pipeline where Terraform already ran). **Zero cloud credentials of any kind are required.** This is the gold-standard path for high-security environments and air-gapped use.

For LLM-based AI refinement, only minimal aggregate metadata may be sent to backends — never sensitive code, secrets, or runtime values. Local AI backends (Ollama) MUST be available for environments that prohibit any external API calls.

**Rationale**: The clear separation between TerraVision (credential-free) and Terraform (the component that needs credentials when used) lets enterprises adopt TerraVision in environments where the security team controls credential boundaries. CI pipelines that already run `terraform plan` for review can pipe the resulting JSON directly into TerraVision in a separate, credential-free job, isolating the credential surface to a single existing pipeline step. State file backends are deliberately not read by TerraVision because that would re-introduce a credential dependency for a use case (diagram generation) that does not require it.

### III. Docs as Code (DaC)

Architecture diagrams MUST be treatable as code artifacts: versioned, automated, and integrated into CI/CD pipelines. Diagrams MUST be generated in build/test/release phases and committed to version control alongside infrastructure code.

**Rationale**: Documentation should follow the same discipline as code - versioned, reviewed, and automated. CI/CD integration ensures diagrams update automatically with infrastructure changes, eliminating manual diagram maintenance overhead.

### IV. Dynamic Parsing & Accuracy

The tool MUST dynamically parse conditionally created resources and variables to generate accurate architecture visuals. Diagrams MUST reflect the actual infrastructure that would be deployed, including conditional logic and variable substitution.

**Rationale**: Static parsing misses conditional resources and variable-driven infrastructure. Dynamic parsing ensures diagrams show what actually gets deployed based on workspace/variable configurations, not just what's theoretically possible.

The full diagram MUST be a complete record: every deployed resource that has a meaning of its own MUST appear in it, however many of the same type there are. Clutter in the full diagram MUST be reduced by grouping (QR-007), never by hiding resources. Only the simplified diagram (`--simplified`) MAY omit, fold or count-summarise resources. Hiding a type outright is reserved for pure configuration parts that duplicate what another icon already shows, and needs maintainer approval.

**Rationale**: People review the full diagram to see what is actually deployed, for example which IAM policies exist. A diagram that silently drops resources to look tidy gives a false picture; the simplified diagram exists for the overview.

### V. Multi-Cloud & Provider Agnostic Design

The architecture MUST support multiple cloud providers (AWS, GCP, Azure) and on-premises infrastructure with consistent icon libraries and styling. Provider-specific implementations MUST follow industry-standard architectural patterns and approved visual styles.

**Rationale**: Organizations operate in multi-cloud environments. Provider-agnostic design allows a single tool to document entire infrastructure portfolios, while consistent styling ensures diagrams remain readable across different cloud platforms.

### VI. Extensibility Through Annotations

Generated diagrams MUST be extensible via YAML-based annotations without modifying source code. Users MUST be able to add custom labels, connections, resources, and titles to supplement auto-generated output. Annotations follow Diagrams as Code principles.

**Rationale**: Automated generation achieves 80-90% completeness but cannot capture external systems, organizational context, or non-Terraform resources. YAML annotations provide declarative, version-controllable extensibility without code modification.

### VII. AI-Assisted Refinement (Optional)

AI-powered diagram refinement MUST remain optional and support multiple backends (cloud-based, local). AI refinement MUST add missing connections, suggest meaningful diagram titles and external actors, generate numbered flow sequences where an end-to-end path exists, and enforce architectural conventions. Local AI options (Ollama) MUST be available for privacy-sensitive environments.

AI refinement MUST NOT modify the deterministic graph data (graphdict, tfdata) — all AI output MUST be expressed as a separate annotation artifact (e.g., `terravision.ai.yml`) or as positional-only edits to a laid-out DOT file that pass a strict validation gate before image generation.

**Rationale**: AI improves diagram quality by applying architectural best practices and detecting missing relationships, but must remain optional to support air-gapped environments. Multiple backend support allows organizations to choose between convenience (cloud) and privacy (local). Resource grouping/simplification was explicitly removed from the mandated capabilities in v1.7.0 because the risk of the AI hiding load-bearing resources outweighed the readability benefit; grouping may return as an opt-in capability in a future amendment once a safe heuristic is proven.

### VIII. Agent-Accessible Interfaces

Machine-facing interfaces (the MCP server and the agent skill) are TerraVision's primary product surface, per the Mission. Every drawing capability such an interface offers MUST be a **projection of the existing CLI, not a second product**: it MUST correspond to a command that already exists, and MUST produce output identical to that command for the same inputs. Helper operations that add no drawing capability (serving the guidance an assistant needs, reading or opening files the interface itself wrote) are permitted.

An agent interface MUST still be an optional dependency, so that a default install stays light. Installing TerraVision without it MUST leave every other command byte-for-byte unaffected, and invoking the interface without it MUST fail with an actionable installation message rather than a traceback.

An agent interface MUST NOT weaken Principle II. It MUST run locally as a subprocess of the calling client, MUST NOT open a network listener, and MUST NOT require cloud credentials of its own. The pre-generated plan path (`--planfile` / `--graphfile`) MUST be reachable through the interface so agents have a fully credential-free option.

Interfaces that consume LLM backends on TerraVision's behalf (`--ai-annotate`) MUST NOT be exposed to an agent. An agent is already a model; having TerraVision call out to a second one inverts the control flow and drags credential handling into a component whose defining property is not needing any.

**Rationale**: The value TerraVision offers an agent is accuracy — a diagram derived from `terraform plan` rather than one inferred from reading code. That value evaporates if the agent surface drifts from the CLI, because the two would then disagree about what the infrastructure is. Constraining the interface to a projection of existing commands keeps a single source of truth, keeps the review burden proportionate, and means agent support cannot become a parallel implementation that rots. Keeping it optional and local preserves the security posture that makes TerraVision adoptable inside strict environments; an agent-facing feature must not be the reason a security team rejects the tool.

## Technical Standards

### Agent Interface Standards

Requirements for any interface that exposes TerraVision to automated agents.

- **AG-001**: Every agent-exposed operation that produces a diagram MUST map to an existing CLI command. New drawing capability MUST be added as a command first, then projected. Helper operations (guidance, reading or opening files the interface wrote) are exempt, but MUST NOT draw.
- **AG-002**: Agent-exposed operations MUST produce output identical to the equivalent command for the same inputs, and this MUST be enforced by a parity test. Non-deterministic content (e.g. generation timestamps) MAY be normalised before comparison.
- **AG-003**: Agent interface dependencies MUST be declared as optional extras, never as core dependencies. They MUST be imported lazily so a default install never pays for them.
- **AG-004**: Agent interfaces MUST NOT expose AI-annotation backends, as required by Principle VIII.
- **AG-005**: Operations that generate files MUST return paths rather than file contents, matching CLI behaviour, and MUST confine writes to a configured output directory. A filename supplied by an agent MUST be reduced to its last path component before use, so that no path or parent reference can place a file outside that directory. Agents naturally supply paths, and rejecting them costs a retry without adding safety.
- **AG-006**: Long-lived interfaces MUST NOT let pipeline behaviour leak between requests. Module-level rendering state and the process working directory MUST be restored after every operation, and `sys.exit()` raised inside the pipeline MUST be contained and reported rather than terminating the process.
- **AG-007**: Where the transport reserves a stream for protocol traffic (e.g. stdout under MCP stdio), pipeline output MUST be diverted away from it, and this MUST be covered by a test asserting the stream stays clean.
- **AG-008**: Where an agent interface depends on behaviour that `tfdata.json` replay fixtures do not reach — notably `tfwrapper`'s init/plan path and the working directory it leaves behind — that dependency MUST be covered by a test that reproduces the behaviour explicitly. Replay sources bypass `tfwrapper` entirely, so a replay-only suite cannot exercise it. Tests that invoke Terraform directly to obtain this coverage MUST be marked `@pytest.mark.slow` per TS-007, and SHOULD be preferred only where the behaviour cannot be reproduced without it.

**Rationale**: AG-006 through AG-008 exist because a server outlives a single command, which invalidates assumptions the CLI is entitled to make — process-global state is set once and never reset, `exit()` is a legitimate way to end a run, and stdout is free for human-readable progress. AG-008 is recorded specifically because a replay-only test suite passed while a real Terraform source silently wrote its diagram to the wrong directory. It requires the behaviour to be covered rather than requiring Terraform to be run, because the marker that identifies a slow test does not exclude it from CI — only from the pre-commit hook — so mandating live Terraform runs would tax every future build for coverage obtainable more cheaply.

### Supported Technologies

- **Language**: Python 3.11+
- **Required Dependencies**: Terraform 1.x, Git, Graphviz
- **Optional Dependencies**: Ollama (for local AI), AWS Bedrock (for cloud AI), `mcp` (for the MCP server, installed via the `[mcp]` extra)
- **Input Formats**: .tf, .tf.json, .tfvars, .tfvars.json, Git repositories, pre-generated JSON
- **Output Formats**: PNG (default), SVG, PDF, BMP, JSON

### Code Organization

#### Provider-Specific Code Isolation

All cloud-specific resource handling logic MUST reside exclusively in provider-specific configuration and handler modules. Common modules shared across all cloud service providers (CSPs) MUST remain provider-agnostic.

**Enforcement Rules**:

- **CO-001**: Cloud-specific configuration MUST be stored in `modules/config/cloud_config_<provider>.py` files (e.g., `cloud_config_aws.py`, `cloud_config_azure.py`, `cloud_config_gcp.py`)
- **CO-002**: Provider-specific resource handlers MUST be implemented in `modules/resource_handlers_<provider>.py` files (e.g., `resource_handlers_aws.py`, `resource_handlers_azure.py`, `resource_handlers_gcp.py`)
- **CO-003**: Common modules (e.g., `graphmaker.py`, `drawing.py`, `fileparser.py`, `interpreter.py`, `tfwrapper.py`) MUST NOT contain hardcoded provider-specific logic or resource types
- **CO-004**: Provider detection and configuration loading MUST use dynamic dispatch patterns to route to provider-specific implementations
- **CO-005**: New cloud provider support MUST follow the established pattern: create `cloud_config_<provider>.py` + `resource_handlers_<provider>.py` without modifying common modules

**Rationale**: Strict separation of provider-specific code from common infrastructure ensures maintainability, testability, and extensibility as new cloud providers are added. This architectural boundary prevents provider-specific logic from polluting shared modules and enables teams to add cloud support without risk of breaking existing providers.

#### Resource Handler Implementation Guidelines

**CRITICAL PRINCIPLE**: Most services DO NOT need custom handlers. TerraVision's core engine (Terraform graph parsing + relationship detection + icon mapping) produces accurate diagrams for the majority of resources. Only implement handlers when the baseline output is demonstrably insufficient.

**When to implement a handler** (ALL must be true):
1. The baseline diagram is confusing, inaccurate, or misleading for that resource type
2. Critical relationships are missing or incorrect
3. The issue cannot be fixed with general config (implied connections, edge nodes, etc.)
4. The pattern affects user comprehension of architecture

**When NOT to implement a handler**:
- Icons display correctly
- Relationships are clear from Terraform dependencies
- Resource placement is logical
- Users can understand the architecture without special handling

All resource handlers MUST follow a **config-first approach**, preferring declarative configuration over imperative Python code. Handlers MUST be implemented using the hybrid configuration-driven architecture in `modules/config/resource_handler_configs_<provider>.py`.

**Enforcement Rules**:

- **CO-005.1**: Most services MUST NOT have custom handlers - trust the baseline Terraform graph parsing
- **CO-006**: Resource handlers MUST be implemented as **Pure Config-Driven** (using only transformation building blocks) whenever possible
- **CO-007**: Resource handlers SHOULD use **Hybrid approach** (config transformations + custom Python function) when combining generic operations with unique logic
- **CO-008**: Resource handlers MAY use **Pure Function** (custom Python only) ONLY when logic is too complex to express declaratively (conditional logic with multiple branches, domain-specific parsing, selective filtering with complex rules)
- **CO-009**: Custom Python handler functions MUST include clear documentation explaining why config-driven approach was insufficient
- **CO-010**: New transformers SHOULD be added to `resource_transformers.py` when 2+ handlers do a similar operation that existing transformers do not cover, replacing the code in those handlers
- **CO-011**: Handler configurations MUST include descriptive `description` field explaining purpose and handler type rationale
- **CO-012**: Parameters ending in `_function` or `_generator` in transformation configs are automatically resolved to function references - use this convention for all callable parameters
- **CO-013**: The transformer library SHOULD stay small (about 30 operations) and SHOULD NOT grow with each cloud provider. A new transformer requires justification that the pattern: (a) appears in 2+ handlers (CO-010), in one provider or across providers, (b) cannot be expressed by composing existing transformers or by a new parameter on one, and (c) represents a general graph operation rather than one resource type's quirk

**Decision Hierarchy** (attempt in order):
1. **Pure Config-Driven** - Use only existing transformers (70% code reduction, easiest to maintain)
2. **Hybrid** - Add new generic transformer if pattern is reusable, supplement with custom function for unique logic
3. **Pure Function** - Only for complex conditional logic that cannot be expressed declaratively

**Rationale**: TerraVision's core Terraform graph parsing handles most resources correctly without custom handlers. Adding handlers prematurely creates maintenance burden and complexity. When handlers ARE needed, config-driven approach reduces code by 70%, improves maintainability through reusable building blocks, and makes transformation logic transparent and testable. Requiring justification for imperative code prevents premature optimization and ensures the transformation library grows to handle common patterns. The automatic function resolution feature enables declarative configs to reference callable parameters without boilerplate. Limiting transformer growth to ~30 operations prevents DSL complexity while leveraging cross-provider reuse (3× multiplier for AWS/Azure/GCP). **Default to no handler; add only when baseline output is insufficient.**

### Quality Requirements

- **QR-001**: Architecture diagrams MUST be generated without requiring deployed infrastructure (work from `terraform plan`, not remote state)
- **QR-002**: Tool MUST handle large Terraform projects (200+ resources) efficiently with simplified diagram options
- **QR-003**: Tool MUST automatically download and parse organizational/external Terraform modules
- **QR-004**: Debug mode MUST export intermediate state (tfdata.json) for troubleshooting without re-running slow terraform operations
- **QR-005**: All CLI commands MUST support both human-readable and JSON output formats
- **QR-006**: Module cache and temporary files MUST use `~/.terravision` directory; cache MUST be clearable via `rm -rf ~/.terravision`
- **QR-007**: When the full diagram has many resources of one type (about 10 or more outside network boxes), they MUST be grouped into a box of their own, and links between such boxes MUST be drawn as one arrow from box to box instead of one arrow per resource. The rule MUST be generic, applying alike to IAM roles, IAM policies, EC2 instances, Lambda functions, Fargate tasks or any other type, and MUST NOT remove any resource

### Testing Standards

- **TS-001**: Changes MUST NOT break terraform plan parsing for supported Terraform versions (1.x)
- **TS-002**: Provider support additions MUST include icon library and resource mapping tests
- **TS-003**: Annotation functionality MUST be tested with valid and malformed YAML inputs
- **TS-004**: CI/CD integration examples MUST be validated against actual pipeline runners
- **TS-005**: Poetry MUST be used for dependency management; all Python commands in documentation and development MUST use `poetry run` prefix (e.g., `poetry run python terravision.py`, `poetry run pytest`)
- **TS-006**: Code MUST be formatted with Black using 88-character line length; CI MUST enforce formatting via `poetry run black --check -v modules`; violations MUST fail builds
- **TS-007**: Pre-commit hooks MUST run non-slow tests (`poetry run pytest -m "not slow"`); terraform-dependent tests MUST be marked with `@pytest.mark.slow`

## Validation System
A validation system has been implemented to enforce safeguards around expected JSON modifications. The process documented in BASELINE_VALIDATION_CHECKLIST.md, EXPECTED_JSON_MODIFICATION_POLICY.md, VALIDATION_FINDINGS.md and POST_IMPLEMENTATION_VALIDATION.md should be used before marking any tasks compelte.


## Development Workflow

### Feature Development

1. **Specification**: New features MUST include user scenarios with acceptance criteria
2. **Testing**: Core functionality changes MUST be validated with real Terraform repositories
3. **Documentation**: New features MUST update README with usage examples and troubleshooting
4. **Backward Compatibility**: Changes MUST maintain compatibility with existing Terraform code, Graph Transformation logic and annotation files. All deterministic JSON output should pass the unit tests to ensure the same values are produced with new code.
5. Format and location changes of config files are permitted when new cloud providers are introduced or where necessary.

### Code Review Requirements

- **CR-001**: Parser changes require validation against 3+ real-world Terraform repositories
- **CR-002**: Icon/styling changes require visual comparison screenshots in PR
- **CR-003**: AI backend changes require testing with both Bedrock and Ollama
- **CR-004**: Security-related changes require explicit threat model consideration
- **CR-005**: Provider-specific code changes MUST NOT modify common modules (enforces CO-001 through CO-005)
- **CR-006**: Changes to an agent-facing interface require evidence of a parity check against the equivalent CLI command (enforces AG-002), and a note on the trust boundary where agent-supplied values reach the filesystem or a subprocess (extends CR-004)

### Release Criteria

- **RC-001**: Each release MUST increment version following semantic versioning in pyproject.toml
- **RC-002**: Breaking changes to annotation YAML format require migration guide
- **RC-003**: New cloud provider support requires icon library with the top 30 services ready for use
- **RC-004**: Performance regressions >20% on reference repositories block release

## Governance

### Constitution Authority

This constitution supersedes all other development practices and documentation. Any conflict between this constitution and other guidance documents MUST be resolved in favor of the constitution. Amendments require documented justification, technical review, and version increment.

### Amendment Procedure

1. **Proposal**: Document proposed change with rationale and impact analysis
2. **Review**: Technical review of implications across codebase and user workflows
3. **Approval**: Maintainer approval required for principle additions/removals
4. **Migration**: Update dependent templates, documentation, and examples
5. **Version**: Increment constitution version following semantic versioning

### Compliance & Enforcement

- **All pull requests** MUST verify compliance with security principles (client-side processing, no credentials)
- **Feature proposals** that violate Code as Source of Truth principle MUST be rejected
- **Architectural changes** requiring server-side processing or cloud credentials MUST provide compelling justification and maintain client-side alternative
- **Complexity additions** (new dependencies, architectural patterns) MUST demonstrate necessity over simpler alternatives
- **Provider-specific changes** MUST comply with Code Organization standards (CO-001 through CO-005)

### Versioning Policy

- **MAJOR**: Backward-incompatible changes to CLI interface, annotation format, or core principles
- **MINOR**: New cloud provider support, new output formats, new AI backends, new agent-facing interfaces, new principles, new technical standards
- **PATCH**: Bug fixes, documentation updates, icon additions, clarifications

**Version**: 1.10.0 | **Ratified**: 2025-12-07 | **Last Amended**: 2026-12-20
