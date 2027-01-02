# AGENTS.md

Instructions for AI coding agents working in this repository: Codex, Claude Code, GitHub Copilot, Cursor and others. This is the only copy; keep everything here. Claude Code (v2.1.277 or later) reads it directly. Do not add a root `CLAUDE.md`: when one exists, Claude Code reads that instead and ignores this file.

## Project Overview

TerraVision is an AI-first tool for professional cloud architecture diagrams: AI assistants use it (through the MCP server and the agent skill) to draw diagrams from a description or from Terraform, and DevOps engineers use it in CI/CD to keep diagrams current from Terraform. It runs 100% client-side, securely parses Terraform plans, and needs no access to cloud environments. The constitution's Mission and Audience section (AI-001 to AI-006) governs how repository content is written: for an assistant to discover and use correctly.

## Before Changing What the Diagram Draws (read first)

Any change to the nodes, links, labels, boxes or arrow directions TerraVision draws goes through this order, stopping at the first that works (constitution CO-005.1 to CO-013). Look for a similar existing behaviour in the config files before writing code:

1. **No change**: the baseline Terraform graph may already be right (`specs/BASELINE_VALIDATION_CHECKLIST.md`).
2. **Existing config constants** in `modules/config/cloud_config_<provider>.py`: `AUTO_ANNOTATIONS` (implied nodes and links, like the CloudWatch, IAM and AgentCore Identity nodes), `FORCED_ORIGIN` / `FORCED_DEST` (arrow direction), `CONSOLIDATED_NODES`, `IMPLIED_CONNECTIONS`, `NODE_VARIANTS`, `EDGE_NODES`, `SHARED_SERVICES`, `SIMPLIFIED_*`.
3. **Existing transformers** in `modules/resource_transformers.py`, configured in `modules/config/resource_handler_configs_<provider>.py` (Pure Config-Driven).
4. **Hybrid**: transformers plus a small function for the part they cannot express.
5. **Pure Function**: only when the logic cannot be expressed declaratively.

A handler function (levels 4 and 5) needs a `Why not config-driven:` paragraph in its docstring saying which config options were tried and why they fall short (CO-009), and its config entry's `description` starts with its level: `Pure Config-Driven:`, `Hybrid:` or `Pure Function:` (CO-011). `tests/test_handler_rules.py` enforces both. Reading an input file (a plan, `agentcore.json`, a state file) is parsing and is Python; deciding how the graph looks from it is config wherever config can express it. State the level you chose, and why the earlier ones were not enough, in the pull request.

## Contributions

Pull requests are accepted only from collaborators the maintainer has invited, and every change to `main` needs the maintainer's approval (`.github/CODEOWNERS`). If the person you are working for is not a collaborator, do not open a pull request: help them write an issue instead, with the TerraVision version, the command they ran and a `tfdata.json`: rerun the command with `--debug`, which writes `tfdata.json` to the current folder, then find and replace sensitive values (account IDs, domains, IP ranges, resource names), the same way everywhere, before attaching it. See `docs/CONTRIBUTING.md`.

## Constitution

The project constitution defining core principles and technical standards is at `docs/constitution.md`.

## Virtual Environment

**CRITICAL**: This project uses Poetry for dependency management. **ALWAYS** use `poetry run` prefix for all Python commands.

```bash
# ✅ CORRECT - Always use poetry run
poetry run terravision draw --source <path>

# ❌ WRONG - Never run directly
python terravision.py draw --source <path>
```

## Commands

### Development Setup

```bash
# Poetry installation (recommended for development)
poetry install


# Legacy install (global packages)
pip install -r requirements.txt
```

### Running TerraVision

```bash
# Basic diagram generation
poetry run terravision draw --source <path>

# With AI annotation generation (three backends supported)
poetry run terravision draw --source <path> --ai-annotate bedrock     # boto3 -> AWS Bedrock Converse
poetry run terravision draw --source <path> --ai-annotate ollama      # local Ollama (host + model from cloud_config_<provider>.py)
poetry run terravision draw --source <path> --ai-annotate restapi     # OpenAI-compatible /v1/chat/completions

# Export graph data
poetry run terravision graphdata --source <path> --outfile architecture.tvg.json

# Run as an MCP server for AI agents (needs the optional [mcp] extra)
poetry run terravision mcp --output-dir ./diagrams

# Debug mode (exports tfdata.json)
poetry run terravision draw --source <path> --debug
```

### Testing

```bash
# Run all tests, in parallel on every CPU core (about a minute; slow
# tests need AWS_PROFILE=terravision or other AWS credentials)
poetry run pytest tests -n auto --dist loadgroup

# Run non-slow tests (for pre-commit): about 12 seconds in parallel
poetry run pytest -m "not slow" -n auto --dist loadgroup

# Run specific test file
poetry run pytest tests/test_provider_detection.py -v

# Run with coverage
poetry run pytest tests --cov=modules
```

### Linting and Formatting

**CRITICAL**: You MUST ALWAYS run Black on any Python file immediately after modifying it. Do not wait until committing — format right after every edit. This is enforced by CI and will cause failures if skipped.

```bash
# ALWAYS run after modifying any Python file
poetry run black <modified_files>

# Check formatting (CI enforced)
poetry run black --check -v modules

# Auto-format all modules
poetry run black modules

# Run pre-commit hooks
pre-commit run --all-files
```

### Building and Releasing

```bash
# Verify dependencies
dot --version      # Graphviz
terraform version  # Must be v1.x
git --version

# Clean cache (troubleshooting)
rm -rf ~/.terravision
```

The MCP pin and the plugin version appear in several manifests. Never edit them by hand; `scripts/set_versions.py` updates them all, and `tests/test_plugin_manifests.py` fails if they disagree:

```bash
poetry version patch                                      # release: new version
poetry run python scripts/set_versions.py --pin           # release: same commit
poetry run python scripts/set_versions.py --plugin patch  # later PR, once pip can install the release
```

Skill-only changes need just the `--plugin` step.

## Architecture

### Multi-Cloud Provider Support

TerraVision supports AWS (full), GCP (partial), and Azure (partial). The architecture uses **dynamic provider detection** and **configuration loading**:

1. **Provider Detection** (`modules/provider_detector.py`): Analyzes Terraform resource prefixes (`aws_`, `azurerm_`, `google_`) to identify cloud providers
2. **Configuration Loader** (`modules/config_loader.py`): Dynamically loads provider-specific configs at runtime
3. **Provider Configs** (`modules/config/cloud_config_*.py`): Each provider has isolated configuration defining icons, relationships, special resources

**Key Pattern:**
```python
# Detection happens once during compilation
provider_detection = detect_providers(tfdata)
tfdata["provider_detection"] = provider_detection

# Throughout codebase, load provider-specific config
provider = get_primary_provider_or_default(tfdata)
config = load_config(provider)  # Returns cloud_config_aws, cloud_config_azure, or cloud_config_gcp
```

### Core Pipeline (compile_tfdata)

The main processing pipeline in `terravision.py` follows this flow:

```
Phase 1: Source Processing (compile_tfdata)
1. tf_initplan()      → Initialize Terraform, run plan
2. tf_makegraph()     → Generate Terraform graph
3. read_tfsource()    → Parse .tf files with HCL2

Phase 2: Provider Detection (compile_tfdata)
4. detect_providers() → Identify cloud provider from resource prefixes

Phase 3: Graph Enrichment (_enrich_graph_data)
5. prefix_module_names() → Handle Terraform modules
6. resolve_all_variables() → Interpolate variables
7. handle_special_cases() → Provider-specific resource processing
8. inject_data_source_nodes() → Add data source nodes to graph
9. add_relations()    → Detect resource dependencies
10. consolidate_nodes() → Merge similar resources
11. add_annotations()  → Apply custom YAML annotations
12. detect_and_set_counts() → Set synthetic count for multi-instance resources
13. handle_special_resources() → VPC, subnet, security group logic
14. handle_variants() → Add resource variants (Lambda runtime, EC2 type)
15. create_multiple_resources() → Handle count/for_each (resource~1, resource~2)
16. cleanup_cross_subnet_connections() → Fix cross-subnet rendering issues
17. reverse_relations() → Fix arrow directions
18. find_bidirectional_links() → Detect two-way connections
19. match_resources() → Match resources across providers/sources
20. handle_numbered_resources() → Run the configs' `numbered_transformations` (Azure zone boxes)
21. drop_links_to_unnumbered_names() → Remove links to a name that became `~1`, `~2`
22. add_entry_points()    → Draw who opens what nothing else calls (AUTO_ANNOTATIONS marked `unless_called`)
23. group_repeated_types() → Box any type with 10+ icons outside a network box (QR-007)
24. place_annotation_groups() → Fill logical groups declared in terravision.yml (user groups beat automatic ones)

Phase 4: Output (draw command only)
25. (Optional) generate_ai_annotations() → Write terravision.ai.yml with AI-suggested labels, titles, flows (--ai-annotate flag)
26. render_diagram()  → Generate Graphviz output
```

### Key Modules

**tfwrapper.py**: Terraform wrapper executing `terraform init`, `plan`, `graph`. Downloads remote modules, handles workspaces, processes terraform.tfvars.

**fileparser.py**: Parses .tf files using python-hcl2, extracts resources, variables, modules, outputs.

**interpreter.py**: Resolves Terraform variables, interpolations, expressions. Handles complex scenarios like `count`, `for_each`, module variables.

**graphmaker.py**: Core graph construction. Detects relationships by scanning resource attributes for references to other resources. Handles numbered resources (`resource~1`, `resource~2`) for count > 1.

**resource_handlers.py**: Dispatcher for provider-specific resource handlers. Routes to `resource_handlers_aws.py`, `resource_handlers_gcp.py`, or `resource_handlers_azure.py`.

**resource_handlers_aws.py / _gcp.py / _azure.py**: Provider-specific logic for VPCs, subnets, security groups, networks. Each has functions like `handle_vpc()`, `handle_subnet()`, `handle_security_group()`.

**drawing.py**: Renders final Graphviz diagram. Uses provider-specific icon libraries, applies styling, handles subgraphs (VPCs, availability zones).

**arrow_labels.py**: Runs on the laid-out DOT where a provider sets `<PROVIDER>_EDGE_LABEL_COLORS` (Google Cloud): takes the white ground off arrow labels, colours each by the box it lies on and moves it off box edges.

**annotations.py**: Processes custom YAML annotations (`terravision.yml`) to add/remove/update nodes and connections.

**helpers.py**: Utility functions for node manipulation, JSON extraction, resource matching. To ask what a node is inside or connects to, use `is_group()`, `containers_of()`, `parent_of()`, `children_of()` and `connections_of()`; `list_of_parents()` also finds what holds a numbered copy (`web~1`, `web["a"]`). To find a name in a text or another name, use `has_name()` or `is_or_copies()`, never `in` or `startswith`: `web` is also in `web_private`.

**mcp_service.py / mcp_server.py**: MCP server exposing TerraVision to AI agents (`terravision mcp`). `mcp_server.py` registers one tool per command — `generate_architecture_graph`, `generate_diagram`, `generate_interactive_html` — as thin wrappers over `mcp_service.py`, which reuses `compile_tfdata()`, `drawing.render_diagram()` and `html_renderer.render_html()` so tool output stays identical to the equivalent command.

`mcp_service.py` holds three guards the CLI never needs, because a server outlives one command:

1. **stdout isolation** — pipeline `click.echo` output is redirected to stderr. Under stdio transport, stdout carries JSON-RPC. (SDK 2.x also diverts fd 1 to stderr; the redirect covers its best-effort fallback path and non-stdio transports.)
2. **Exit containment** — `sys.exit()` in the pipeline (e.g. `tfwrapper.setup_tfdata` on an empty plan) would kill the server, so `SystemExit` and `TerravisionError` become `McpServiceError`.
3. **Global state restoration** — `drawing.DIAGRAM_FONTSIZE`/`ICONSIZE`, `helpers.USE_TF_NAMES`/`USE_RESOURCE_NAMES`/`_RESOURCE_ORIGINAL_META` and the `resource_classes` diagram contextvar are saved and restored per call, or options leak between requests.

All pipeline work is serialised under one lock: output paths resolve against `Path.cwd()`, so directing output requires `chdir`, which is process-global. `mcp` is an optional dependency (`[project.optional-dependencies]`), imported lazily. AI annotation is deliberately not exposed. Tests: `tests/test_mcp_service.py` (no `mcp` import needed) and `tests/test_mcp_server.py` (`importorskip`, includes CLI-parity assertions). See `docs/mcp-server.md`.

**detect_multi_instance_resources.py**: Configuration-driven detection of resources requiring synthetic count. Detects resources deployed across multiple subnets/zones/networks without explicit Terraform count, sets synthetic count attribute for automatic numbering.

### Multi-Instance Resource Detection

**Purpose**: Automatically detect and number resources that span multiple availability zones, subnets, or networks but lack explicit Terraform `count` or `for_each` attributes. Count detection logic is in `graphmaker.py:detect_and_set_counts()`.

### Full Diagram Shows Everything (constitution IV, QR-007)

**⚠️ CRITICAL**: never hide resources in the full diagram to reduce clutter, however many of one type there are (IAM policies, Lambdas, EC2 instances, Fargate tasks...). Reduce clutter by grouping instead: a type with many instances gets its own box, and links between boxes are drawn as one box-to-box arrow. Only `--simplified` may remove, fold or count-summarise resources (`SIMPLIFIED_REMOVE_NODES`, `SIMPLIFIED_SUMMARY`). Do not add a type to `HIDE_NODES` without the maintainer's approval; it is only for configuration parts that duplicate what another icon already shows.

### Resource Handlers Pattern

**⚠️ CRITICAL PRINCIPLE**: Most services DO NOT need custom handlers. TerraVision's core engine (Terraform graph parsing + relationship detection + icon mapping) produces accurate diagrams for the majority of resources. **Default to no handler; add only when baseline output is demonstrably insufficient.**

**⚠️ MANDATORY VALIDATION BEFORE IMPLEMENTING HANDLERS**:

**📋 Complete the full validation checklist**: See `specs/BASELINE_VALIDATION_CHECKLIST.md` for the comprehensive validation process.

Before implementing ANY handler, you MUST complete this validation process:

1. **Generate Baseline Diagram**:
   - Create real Terraform code for the resource type
   - Run TerraVision WITHOUT any custom handler
   - Save the output graph JSON

2. **Analyze Baseline Output**:
   - Are the resources visible? (icons, labels)
   - Are the connections correct? (arrows show dependencies)
   - Is the hierarchy clear? (VPC → subnet → resources)
   - Can users understand the architecture?

3. **Decision**:
   - ✅ If baseline is clear → **STOP! No handler needed.**
   - ❌ If baseline is confusing → Document specific issues, proceed to handler

4. **Document Justification**:
   - What specific diagram problem does the handler solve?
   - Include baseline output vs. expected output comparison
   - Cannot be subjective "looks better" - must fix actual confusion/inaccuracy

**Example - API Gateway (Handler NOT Needed)**:
- Baseline shows: `Lambda → Integration → Method → Resource → API`
- This is clear and accurate!
- Custom handler trying to parse URIs added complexity for no benefit
- Result: No handler implemented ✅

**Example - Security Groups (Handler Needed)**:
- Baseline shows: `EC2 → Security Group` (simple dependency)
- Missing: Ingress/egress rules, which SG allows which traffic
- Problem: Can't understand network security model
- Result: Custom handler parses rules, adds directional arrows ✅

**When to implement a handler** (ALL must be true):
1. Baseline diagram is confusing, inaccurate, or misleading
2. Critical relationships are missing or incorrect
3. Cannot be fixed with general config (implied connections, edge nodes)
4. Pattern affects user comprehension

**When NOT to implement a handler**:
- Icons display correctly ✓
- Relationships clear from Terraform dependencies ✓
- Resource placement is logical ✓
- Architecture is understandable ✓

**Examples of services that DON'T need handlers**:
- `aws_s3_bucket` - Icon displays, connections from Lambda/EC2 work via Terraform graph
- `aws_dynamodb_table` - Relationships to Lambda work automatically
- `aws_sqs_queue` - Standard queue-to-Lambda pattern works without handler
- Most compute, storage, and database services work fine with baseline parsing

**Examples of services that DO need handlers**:
- `aws_security_group` - Bidirectional relationships + numbered resource matching (complex logic)
- `aws_vpc` / `aws_subnet` - Hierarchical containment (VPC → AZ → Subnet) not in Terraform graph
- `aws_api_gateway_rest_api` - Sub-resources need consolidation + integration parsing

TerraVision uses a **config-driven resource handler architecture** per constitution CO-005.1 through CO-013 that supports three handler types:

#### Constitutional Requirements (CO-005.1 through CO-013)

- **CO-005.1**: Most services MUST NOT have custom handlers - trust baseline Terraform graph parsing

- **CO-006**: Handlers MUST be Pure Config-Driven whenever possible
- **CO-007**: Handlers SHOULD use Hybrid approach when combining generic operations with unique logic
- **CO-008**: Handlers MAY use Pure Function ONLY when logic is too complex for declarative expression
- **CO-009**: Custom functions MUST document why config-driven was insufficient
- **CO-010**: A new transformer is justified when 2+ handlers do a similar operation that existing transformers (or a new parameter on one) do not cover; it replaces the code in those handlers
- **CO-011**: Configurations MUST include descriptive `description` field
- **CO-012**: Parameters ending in `_function` or `_generator` auto-resolve to function references
- **CO-013**: Transformer library SHOULD stay small (~30 operations, currently 19) and not grow per provider

#### Handler Types

**Decision Hierarchy** (attempt in order):
1. Pure Config-Driven (preferred)
2. Hybrid
3. Pure Function (only when necessary)

**Current AWS Handler Distribution**:
- **Pure Config-Driven**: 23 of 32 (e.g., `aws_eks_node_group`, `aws_elasticache_replication_group`)
- **Hybrid**: 4 of 32 (e.g., `aws_appautoscaling_target`, `aws_efs_file_system`, `aws_s3_bucket`)
- **Pure Function**: 5 of 32 (e.g., `aws_security_group`, `aws_lb`, `aws_eks`)

**1. Pure Config-Driven** (Preferred)
- Uses only declarative transformation building blocks (19 available transformers)
- Defined in `modules/config/resource_handler_configs_aws.py`
- Example: `aws_elasticache_replication_group` (expansion + suffix matching)
- **When to use**: Pattern matches existing transformers exactly

**2. Hybrid**
- Uses transformations + custom Python function
- Transformations run first (or last via `handler_execution_order`)
- Examples:
  - `aws_s3_bucket` (region boxes by transformer + an arrow for each replication rule)
  - `aws_efs_file_system` (links by transformer + mount target handling)
- **When to use**: Generic operations + unique parsing/matching logic

**3. Pure Function** (Complex Logic Only)
- Uses only custom Python code
- Defined in `resource_handlers_aws.py`, referenced in config
- Examples: `aws_security_group`, `aws_eks`
- **When to use**: Complex conditional logic with multiple branches that transformers cannot express declaratively

#### Configuration Location

All handlers are defined in `modules/config/resource_handler_configs_<provider>.py`:

```python
RESOURCE_HANDLER_CONFIGS = {
    # Pure Config-Driven
    "aws_vpc_endpoint": {
        "description": "Move VPC endpoints into VPC parent and delete endpoint nodes",
        "transformations": [
            {"operation": "move_to_parent", "params": {...}},
            {"operation": "delete_nodes", "params": {...}},
        ],
    },

    # Hybrid (transformations + custom function)
    "aws_subnet": {
        "description": "Create availability zone nodes and link to subnets",
        "handler_execution_order": "before",  # Run custom function FIRST
        "additional_handler_function": "aws_prepare_subnet_az_metadata",
        "transformations": [
            {"operation": "insert_intermediate_node", "params": {...}},
        ],
    },

    # Pure Function
    "aws_security_group": {
        "description": "Process security group relationships and reverse connections",
        "additional_handler_function": "aws_handle_sg",
    },
}
```

#### Execution Order

By default, transformations run first, then the custom handler function. Use `handler_execution_order: "before"` to reverse this:

```python
"handler_execution_order": "before",  # Run custom function BEFORE transformations
"handler_execution_order": "after",   # Run custom function AFTER transformations (default)
```

#### Legacy Pattern (Deprecated)

The old `AWS_SPECIAL_RESOURCES` dict in `cloud_config_*.py` is deprecated in favor of the config-driven approach:

```python
# OLD (Deprecated)
AWS_SPECIAL_RESOURCES = {
    "aws_vpc": "handle_vpc",
    "aws_subnet": "handle_subnet",
}
```

The `handle_special_resources()` function in `graphmaker.py` now uses `RESOURCE_HANDLER_CONFIGS` from the config files.

### Numbered Resources (Count/For_Each)

Resources with `count > 1` or `for_each` are expanded into numbered instances with `~` suffix:

- `aws_instance.web` with count=3 becomes `aws_instance.web~1`, `aws_instance.web~2`, `aws_instance.web~3`
- Connections are matched by suffix: `web~1 → db~1`, `web~2 → db~2`
- Security groups are extended to match numbered resources they protect

**CRITICAL: per-instance values come from the plan**

`create_multiple_resources()` deep-copies the base resource's metadata, so an expression such as `zone = "${tostring(count.index + 1)}"` is the same text on every numbered copy in `meta_data`. Never evaluate it: it comes from untrusted source, and the plan already holds each instance's answer in `original_metadata`. Config reads it with `plan_metadata_keys` on `insert_intermediate_node` (see the Azure zone boxes, `numbered_transformations` on `azurerm_` in `resource_handler_configs_azure.py`); a handler reads `original_metadata` under the numbered name, and under the name without `~N` for copies TerraVision numbered itself.

`numbered_transformations` in a handler config are the same transformers as `transformations`, run after numbering and matching, for boxes that depend on which copy a resource is.

### AI Annotation Pipeline

Three AI backends generate annotation files:

**Bedrock**: AWS Bedrock Converse streaming API via `boto3`. Authenticates through the standard AWS credential chain (env vars, `~/.aws/credentials`, IAM role, SSO). Region defaults to `us-east-1` (override via `TV_BEDROCK_REGION`); model defaults to `us.anthropic.claude-haiku-4-5-20251001-v1:0` (override via `TV_BEDROCK_MODEL_ID`). No infrastructure to deploy — the previous API Gateway + Lambda proxy stack has been removed.

**Ollama**: Local Ollama server. Host and model are configured per-provider via `OLLAMA_HOST` (default `http://localhost:11434`) and `OLLAMA_MODEL` (default `llama3`) in `modules/config/cloud_config_<provider>.py`. Any model already pulled to the server is valid.

**REST API**: Any OpenAI-compatible `/v1/chat/completions` endpoint with SSE streaming. Configured via `TV_RESTAPI_URL`, `TV_RESTAPI_KEY`, and `TV_RESTAPI_MODEL` (all required). Works with OpenAI, Anthropic via LiteLLM, vLLM, LM Studio, OpenRouter, or any custom proxy speaking the OpenAI schema.

**All backends**: `TV_AI_TEMPERATURE` (default 0; empty or `none` omits it) and `TV_AI_MAX_TOKENS` (default 10000). Bedrock and REST retry once without the temperature when the model rejects it (issue #215). A saved `terravision.ai.yml` applies whenever a run produces no fresh AI output, with or without `--ai-annotate` (issue #214).

The old `refine_with_llm()` function and provider-specific `*_REFINEMENT_PROMPT` constants have been removed. They are replaced by:

- **`generate_ai_annotations(tfdata, backend, source_dir)`** in `modules/llm.py`: Assembles a prompt from the graphdict and HCL context, streams the LLM response, validates resource references, and writes `terravision.ai.yml` with `generated_by` metadata. Uses a single `ANNOTATION_PROMPT` constant (not per-provider prompts). The deterministic graph is never modified by AI.
- Three streamers: `_stream_ollama_text()`, `_stream_bedrock_text()` (boto3 `bedrock-runtime.converse_stream`), `_stream_restapi_text()` (OpenAI SSE). Three preflight checks: `check_ollama_server()`, `check_bedrock_credentials()` (calls `sts:GetCallerIdentity` so preflight needs no Bedrock IAM perms), `check_restapi_endpoint()`.

### Icon Libraries

Icons are PNG files in `resource_images/<provider>/<category>/`, from each provider's official icon pack under the pack's own names and folders: `poetry run python scripts/import_icons.py aws` (or `azure`, `gcp`) downloads the pack(s) pinned in the script and renders every icon from its SVG (bump the URL there for a new pack). The import never touches `retired/` (icons of services the provider discontinued, still mapped to their Terraform types) or `terravision/` (TerraVision's own, such as `blank`, and provider icons the current pack no longer has but a type still uses), and it stops if an icon in use is no longer in the pack, so the mapping can be fixed first.

For each cloud (`aws`, `azure`, `gcp`), `resource_classes/<provider>/` holds:

- `icons.py`: one class per icon file, generated by `scripts/generate_icon_classes.py`. Never edit it; rerun the script after adding, renaming or removing icon files (`tests/test_icon_classes.py` fails when it is stale).
- `terraform_icons.yml`: which icon each Terraform type draws with (`aws_dx_gateway: networking-content-delivery/direct-connect-gateway`). Edit this to give a type an icon or change it, then run `scripts/gen_node_types.py` so the published node-type list, and the per-cloud type counts in the README and docs, include it. Pseudo-nodes can borrow a shared icon by its path under `resource_images/` (`tv_azurerm_server: generic/compute/rack`).
- `groups.py`: hand-written container classes (VPCs, subnets, groups) and the types drawn as containers. A type is either here or in `terraform_icons.yml`, never both.

`resource_classes/generic/` and `resource_classes/onprem/` hold shared fallback icons.

## Important Patterns

### Adding New Cloud Provider

**Follow config-driven architecture per CO-006 through CO-013**:

1. Create `modules/config/resource_handler_configs_<provider>.py` with handler configurations (PRIMARY)
2. Create `modules/config/cloud_config_<provider>.py` with provider constants (edge nodes, icon library, etc.)
3. Create `modules/resource_handlers_<provider>.py` with custom functions (ONLY for Hybrid/Pure Function handlers)
4. Add provider prefix to `PROVIDER_PREFIXES` in `provider_detector.py`
5. Add icons to `resource_images/<provider>/<category>/`, add the provider to `CLOUDS` in `scripts/generate_icon_classes.py` and run it, and map Terraform types in `resource_classes/<provider>/terraform_icons.yml`
6. Update tests in `tests/test_provider_detection.py`

**Cross-Provider Reusability**: Aim for 70-80% transformer reuse across providers. Example: `expand_to_numbered_instances` used for AWS EKS → Azure AKS → GCP GKE node groups.

### Testing Provider-Specific Code

When modifying provider-specific functionality, always run:
```bash
poetry run pytest tests/test_provider_detection.py -v
poetry run pytest tests/test_config_loader.py -v
poetry run pytest tests/test_<provider>_resources.py -v
```

### Terraform Plan Metadata

Attributes marked `(known after apply)` in Terraform plans appear as boolean `True` in `original_metadata`/`meta_data`. Always guard against this when reading metadata values (e.g., `availability_zone`, `id`, `arn`, `vpc_id`). Use `value is True or str(value) == "True"` to detect computed markers.

### Debug Workflow

When debugging Terraform parsing issues:
```bash
# Generate debug output
poetry run terravision draw --source <path> --debug

# Inspect tfdata.json (contains all_resource, original_metadata, graphdict)
cat tfdata.json | jq '.graphdict'

# Replay from debug file (skips terraform init/plan)
poetry run terravision draw --source tfdata.json
```

### Pre-commit Hooks

The repo uses pre-commit to run pytest on non-slow tests before each commit. Hook defined in `.pre-commit-config.yaml`.

## CI/CD

GitHub Actions workflow (`.github/workflows/lint-and-test.yml`) runs on push/PR to main:

1. Installs Poetry, Python 3.14, Terraform, Graphviz
2. Runs Black formatter check on `modules/` directory
3. Executes pytest test suite
4. Uses AWS OIDC for integration tests requiring AWS credentials

## Configuration Files

**pyproject.toml**: Poetry dependencies, Black config (line-length 88), isort config
**requirements.txt**: Pip fallback for non-Poetry users
**.pre-commit-config.yaml**: Pre-commit hook running pytest
**.github/workflows/lint-and-test.yml**: CI pipeline

## Critical Constants

### In `resource_handler_configs_<provider>.py` (PRIMARY - Config-Driven)

- `RESOURCE_HANDLER_CONFIGS`: Dict mapping resource types to handler configurations
  - Pure Config-Driven: Only `transformations` array
  - Hybrid: `transformations` + `additional_handler_function`
  - Pure Function: Only `additional_handler_function`
  - All require `description` field explaining handler type rationale (CO-011)

### In `cloud_config_<provider>.py` (SECONDARY - Provider Constants)

- `PROVIDER_PREFIX`: Resource name prefix(es) (e.g., `["aws_"]` or `["azurerm_", "azuread_"]`)
- `ICON_LIBRARY`: Path to icon directory
- `EDGE_NODES`: Resources at diagram boundaries (API Gateway, CloudFront, etc.)
- `GROUP_NODES`: Resources that create subgraphs (VPCs, resource groups)
- `LOGICAL_GROUP_NODES`: The generic box an annotation declares a logical group with (`aws_group`, `azurerm_group`, `tv_gcp_logical_group`)
- `NODE_VARIANTS`: Resources with variants (Lambda runtime, EC2 type)
- `IMPLIED_CONNECTIONS`: Keywords that imply connections
- `REVERSE_ARROW_LIST`: Resources requiring reversed arrow direction
- `FORCED_DEST/FORCED_ORIGIN`: Resources with fixed connection direction
- `SHARED_SERVICES`: Resources shared across modules (IAM roles, etc.). Arrows to them are left out, unless an icon would then float with no box and no arrow
- `OUTERMOST_BOXES`: Boxes that hold most of a diagram (a resource group, a region), which do not count as a box for that
- `EDGE_LABEL_COLORS`: Colours arrow labels may take when drawn without their white ground; unset keeps the ground
- `AUTO_ANNOTATIONS`: Nodes and links the infrastructure implies. A rule can depend on the plan's values (`only_if`, `unless`) and on nothing else calling the node (`unless_called`, which ignores the types in `NOT_CALLERS`: what an app runs in)

**Deprecated (Legacy)**:
- `SPECIAL_RESOURCES`: Replaced by `RESOURCE_HANDLER_CONFIGS` in handler config files
- `HIDE_NODES`: Now defined in `RESOURCE_HANDLER_CONFIGS` via `delete_nodes` transformer

**⚠️ IMPORTANT**: For resource consolidation (merging multiple resources into one node), use `CONSOLIDATED_NODES` directly in `cloud_config_<provider>.py`. DO NOT use transformers for consolidation - the `consolidate_into_single_node` transformer was removed in favor of the simpler, centralized `CONSOLIDATED_NODES` mechanism.

## Testing Philosophy

- **Unit tests**: Test individual functions in isolation (`tests/*_unit_test.py`)
- **Integration tests**: Test full pipeline with real Terraform code (`tests/integration_test.py`)
- **Provider tests**: Validate provider detection and config loading (`tests/test_provider_detection.py`, `tests/test_config_loader.py`)
- **Validation tests**: Test output quality and catch rendering issues (`tests/test_validation.py`)
- **Mark slow tests**: Use `@pytest.mark.slow` for tests that run terraform commands

## Graph Validation

**CRITICAL**: TerraVision includes validation checks to catch common issues that cause rendering problems or incorrect diagrams.

### Validation Functions (modules/helpers.py)

- `validate_no_shared_connections()`: Detects when multiple groups (subnets, AZs) share connections to the same resource, which causes graphviz rendering issues
- `validate_graphdict()`: Aggregates all validation checks

### Shared Connection Violations

**Problem**: When multiple group nodes point to the same resource, graphviz cannot render correctly.

Example violation:
```json
{
  "aws_subnet.a": ["aws_instance.web"],
  "aws_subnet.b": ["aws_instance.web"]
}
```

**Solution**: Resources must be expanded into numbered instances:
```json
{
  "aws_subnet.a": ["aws_instance.web~1"],
  "aws_subnet.b": ["aws_instance.web~2"],
  "aws_instance.web~1": [],
  "aws_instance.web~2": []
}
```

### Running Validation

Validation tests run automatically in `tests/test_validation.py`:
- `test_no_shared_connections_in_expected_outputs`: Validates all expected JSON files
- These tests should NEVER be skipped or modified to pass
- If validation fails, fix the handler to expand resources, don't regenerate expected JSON

### When Implementing Handlers

Before marking a task complete:
1. Run validation tests: `poetry run pytest tests/test_validation.py -v`
2. If validation fails, resources need to be expanded into numbered instances
3. Add expansion logic to the handler (see numbered resources pattern below)
4. DO NOT regenerate expected JSON to bypass validation

## Expected JSON Modification Policy

**CRITICAL RULE**: Expected test outputs (`tests/json/expected-*.json`) should RARELY be modified. When tests fail, the default assumption is that the code has a bug, NOT that the expected output is wrong.

See `specs/EXPECTED_JSON_MODIFICATION_POLICY.md` for complete policy.

### Quick Rules

✅ **ONLY modify expected JSON when**:
- Adding a new test case for a new feature
- Explicit user request to change rendering behavior
- Bug fix that improves accuracy (with user approval)
- Validation failure with approved fix

❌ **NEVER modify expected JSON to**:
- Make failing tests pass without investigation
- Fix side effects from other changes without fixing the handler
- Bypass validation failures
- "Improve" output without user approval

### Required Process

1. **Investigate WHY test failed** (don't just look at the diff)
2. **Get user approval** before modifying expected JSON
3. **Document thoroughly** in commit message
4. **Validate no regressions** after modification

### Red Flags

🚩 Batch regeneration of multiple expected files
🚩 "Tests failed → Regenerate expected → Tests pass ✓"
🚩 No investigation of root cause
🚩 "Looks fine to me" without user approval

**If in doubt, ask the user before modifying expected JSON.**

## Known Constraints

- Terraform must be v1.x (v0.x not supported)
- Requires external dependencies: Graphviz (`dot`), Git, Terraform
- **Optional**: Terragrunt v0.50+ (only needed when `--source` points to a Terragrunt project; auto-detected via `terragrunt.hcl` presence)
- Security groups require special handling due to complex ingress/egress rules
- Module paths must be resolvable (read in place from Terraform's `.terraform/modules`; only what is missing there is cloned to `~/.terravision/`, where later runs update it if it changed and use it as it is when offline)
- JSON debug files from different TerraVision versions may not be compatible

### Resource Graph Depends on Terraform Plan (Critical)

The resource graph (`graphdict`) is built **entirely from `terraform plan` output**, not from .tf file parsing:

1. `tf_initplan()` runs `terraform plan` → produces `tf_resources_created`
2. `setup_tfdata()` creates graph nodes from `tf_resources_created` (plan data)
3. `tf_makegraph()` adds edges from `terraform graph` output
4. `read_tfsource()` only supplements with metadata for variable resolution — it **never creates nodes**

**Implication**: If `terraform plan` fails, there is no way to produce a resource graph from .tf files alone without reimplementing Terraform's evaluation engine (conditionals, count/for_each, functions, module expansion). The code does a hard `exit()` if no `resource_changes` exist in plan data (`tfwrapper.py:setup_tfdata`).

### Multiple Variable Files

The `--varfile` flag supports multiple values (e.g., `--varfile a.tfvars --varfile b.tfvars`). Multiple `--source` values are not supported — use a single source path per invocation.

### Data Source Injection (Cross-Stack Resources)

When Terraform code uses `data` sources to reference resources managed by another stack (e.g., `data "aws_vpc"` looking up a VPC created elsewhere), TerraVision can inject these into the diagram via `inject_data_source_nodes()` in `graphmaker.py`.

**How it works**:
1. Collects data sources from `prior_state` in the Terraform plan output
2. Filters out lookup-only types (`aws_ami`, `aws_availability_zones`, etc.) via `EXCLUDED_DATA_SOURCE_TYPES`
3. Injects referenced data sources as graph nodes (flagged `_data_source=True`)
4. Creates edges from `terraform graph` for data source dependencies
5. Synthesizes parent nodes when needed (e.g., creates a synthetic VPC if injected subnets reference a `vpc_id` with no matching `aws_vpc` in the graph)
6. Places data source nodes inside subnets by matching `subnet_id` metadata

**Limitation**: This only works within a single `terraform plan` — data sources must be in the plan's `prior_state` to be injected. Separate repos with separate plans cannot cross-reference each other's resources directly.

### Terragrunt Support

TerraVision auto-detects Terragrunt sources by scanning for `terragrunt.hcl` files. No new CLI flags needed. Requires Terragrunt v0.50+ (unified `run-all` syntax).

- **Single-module**: When `terragrunt.hcl` is in the source directory, TerraVision delegates to `terragrunt init/plan`, then runs `terraform show/graph` directly in `.terragrunt-cache`
- **Multi-module**: When child directories contain `terragrunt.hcl`, TerraVision runs each module's plan independently, merges results with `module.<name>.` prefixes, and parses `dependency` blocks with python-hcl2 to inject cross-module references. The existing `add_relations()` code discovers cross-module edges automatically.
- **Binary check**: Terragrunt binary is checked lazily when a Terragrunt source is detected, not at startup
- **Key module**: `modules/tgwrapper.py` — detection, plan execution, plan merging, HCL dependency parsing

#### Backend Override Mechanism (Critical)

Terragrunt projects typically configure remote backends (S3, GCS, Azure) via `generate "backend"` or `remote_state` blocks in `root.hcl`. TerraVision doesn't need remote state — it only needs plan output. The override mechanism:

1. **Override file**: `terravision_override.tf` is written to each module's source directory, forcing `backend "local"`. Terragrunt copies ALL `.tf` files from the module directory into `.terragrunt-cache`, even for remote `terraform.source` URLs, so the override reaches Terraform via the standard `_override.tf` naming convention.
2. **`-reconfigure` flag**: Passed both as a CLI arg to `terragrunt init` and via `TF_CLI_ARGS_init=-reconfigure` env var. The env var is critical because it also affects Terragrunt's auto-init of dependency modules (to read their outputs).
3. **Multi-module**: Override files must be written to ALL child modules BEFORE any plans run. This ensures that when Terragrunt auto-inits a dependency module to read outputs, the dependency also uses the local backend. Without state, outputs are empty, so Terragrunt falls back to `mock_outputs`.

#### Cache Directory Structure

Terragrunt downloads sources into `.terragrunt-cache/<hash1>/<hash2>/`. For source URLs with `//subfolder` (e.g., `git::https://...//modules/vpc`), Terraform runs in the subfolder, NOT the repo root. `_find_terragrunt_cache_dir()` locates the actual working directory by searching for Terragrunt-generated files (`backend.tf`/`provider.tf` containing the Terragrunt signature).

#### Decode Phase: terraform directly, not terragrunt

After init/plan, `terraform show -json` and `terraform graph` run directly in the cache directory (not via `terragrunt`). This is necessary because `terragrunt show` can trigger auto-init, which re-processes the cache (re-downloads source, re-runs generate blocks) and disrupts the backend state between the plan and decode phases.

#### Dependency Parsing and Cross-Module Links

- `_parse_tg_dependencies()` uses python-hcl2 to extract `dependency` blocks and `inputs` referencing `dependency.<name>.outputs.<key>`
- `_inject_dependency_refs()` maps output key names to resource types (e.g., `vpc_id` → `aws_vpc.*`) and adds direct edges in graphdict
- **Graceful degradation**: If python-hcl2 can't parse a `terragrunt.hcl` (e.g., uses Terragrunt-specific functions not supported by python-hcl2), cross-module links for that module are skipped with a warning — the diagram still renders

#### Common Terragrunt Patterns Supported

- `include "root" { path = find_in_parent_folders("root.hcl") }`
- `locals` with `read_terragrunt_config(find_in_parent_folders("account.hcl"))`
- `dependency` blocks with `mock_outputs`
- Remote git sources: `git::https://...`, `git@github.com:...` (with `//subfolder` and `?ref=tag`)
- `generate "backend"` / `generate "provider"` blocks

#### Docker Considerations

When running TerraVision in Docker against Terragrunt projects:
- Mount the **entire infrastructure repo root**, not just a subdirectory — `find_in_parent_folders()` needs parent HCL files to be reachable
- Mount `~/.ssh` for private git sources (`-v ~/.ssh:/root/.ssh`)
- SSH must be available in the container for `git@github.com:` sources

## Active Technologies
- Python 3.11+ (as per pyproject.toml)
- Graphviz (for diagram rendering and cluster styling)
- Terraform 1.x + python-hcl2 (for .tf parsing)
- File-based intermediate state (JSON via --debug)
