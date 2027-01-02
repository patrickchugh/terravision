# Usage Guide

## Quick Start Examples

### Diagram from a JSON Graph (no Terraform)

Save a graph as `architecture.tvg.json` and render it. No Terraform code or cloud credentials are needed:

=== "AWS"

    ```json
    {
      "tv_aws_users.users": ["aws_cloudfront_distribution.cdn"],
      "aws_cloudfront_distribution.cdn": ["aws_s3_bucket.static_site", "aws_alb.api"],
      "aws_vpc.main": ["aws_subnet.public~1", "aws_subnet.private~1"],
      "aws_subnet.public~1": ["aws_alb.api"],
      "aws_subnet.private~1": ["aws_lambda_function.orders"],
      "aws_alb.api": ["aws_lambda_function.orders"],
      "aws_lambda_function.orders": ["aws_dynamodb_table.orders", "aws_sqs_queue.events"]
    }
    ```

=== "Azure"

    ```json
    {
      "tv_azurerm_users.users": ["azurerm_cdn_frontdoor_profile.edge"],
      "azurerm_cdn_frontdoor_profile.edge": ["azurerm_linux_web_app.api"],
      "azurerm_resource_group.app": ["azurerm_virtual_network.main", "azurerm_mssql_database.orders", "azurerm_servicebus_queue.events", "azurerm_key_vault.secrets"],
      "azurerm_virtual_network.main": ["azurerm_subnet.app"],
      "azurerm_subnet.app": ["azurerm_linux_web_app.api"],
      "azurerm_linux_web_app.api": ["azurerm_mssql_database.orders", "azurerm_servicebus_queue.events", "azurerm_key_vault.secrets"]
    }
    ```

=== "GCP"

    ```json
    {
      "tv_gcp_users_icon.users": ["google_compute_global_forwarding_rule.lb"],
      "google_compute_global_forwarding_rule.lb": ["google_cloud_run_v2_service.api"],
      "google_cloud_run_v2_service.api": ["google_sql_database_instance.orders", "google_pubsub_topic.events", "google_storage_bucket.assets"],
      "google_pubsub_topic.events": ["google_cloudfunctions2_function.worker"]
    }
    ```

```bash
terravision draw --source architecture.tvg.json --format svg
```

See the [Graph Format](graph-format.md) for the rules and [Node types](node-types.md) for every icon.

### Generate Your First Diagram

```bash
# Basic usage - analyze current directory
terravision draw

# Specify source directory
terravision draw --source ~/projects/my-terraform-code

# Open diagram automatically after generation
terravision draw --source ~/projects/my-terraform-code --show
```

### Try It on the Bundled Test Fixtures

If you're not ready to point TerraVision at your own Terraform yet, the repo ships with real Terraform projects under [`tests/fixtures/`](https://github.com/patrickchugh/terravision/tree/main/tests/fixtures) that you can use to see the tool in action. Clone the repo first, then run any of the examples below:

```bash
git clone https://github.com/patrickchugh/terravision.git
cd terravision
```

=== "AWS"

    EKS cluster in auto mode (fully managed node groups, ingress controller, sample workload):

    ```bash
    terravision draw --source tests/fixtures/aws_terraform/eks_automode --show
    ```

    Other AWS fixtures worth trying:
    `api_gateway_rest_lambda`, `dynamodb_streams_lambda`, `ecs-ec2`, `elasticache_redis`, `sagemaker_endpoint`, `stepfunctions_multi_service`, `waf_cloudfront`, `static-website`.

=== "Azure"

    VM scale set behind a load balancer in a VNet:

    ```bash
    terravision draw --source tests/fixtures/azure_terraform/test_vm_vmss --show
    ```

    Other Azure fixtures worth trying:
    `test_aks` (AKS cluster), `test_appgw_lb` (Application Gateway + LB).

=== "GCP"

    Classic three-tier web app (GCE + LB + Cloud SQL):

    ```bash
    terravision draw --source tests/fixtures/gcp_terraform/three_tier_webapp --show
    ```

    Other GCP fixtures worth trying:
    `us4_gke_cluster` (GKE), `us6_serverless` (Cloud Run / Functions), `us8_vpc_firewall` (networking), `us9_data_services` (BigQuery, Pub/Sub, Dataflow).

=== "Terragrunt"

    Multi-module Terragrunt project — TerraVision auto-detects `terragrunt.hcl` and stitches each module into one diagram:

    ```bash
    terravision draw --source tests/fixtures/terragrunt-multi --show
    ```

!!! tip "Skip the `--show` flag"
    Omit `--show` to generate the PNG without opening a viewer — useful in CI or over SSH. The default output file is `architecture.png` in the current directory.

---

## Commands

### `terravision draw`

Generates architecture diagrams from Terraform code.

**Syntax:**
```bash
terravision draw [OPTIONS]
```

**Common Options:**

| Option | Description | Default | Example |
|--------|-------------|---------|---------|
| `--source` | Source location (folder, Git URL, or JSON) | Current directory | `./path-to-your-terraform` |
| `--format` | Output format (png, svg, pdf, bmp) | `png` | `--format svg` |
| `--outfile` | Output filename | `architecture` | `--outfile my-diagram` |
| `--workspace` | Terraform workspace | `default` | `--workspace production` |
| `--varfile` | Variable file (can use multiple times) | None | `--varfile prod.tfvars` |
| `--show` | Open diagram after generation | False | `--show` |
| `--simplified` | Generate simplified high-level diagram | False | `--simplified` |
| `--annotate` | Path to annotations YAML file | None | `--annotate custom.yml` |
| `--ai-annotate` | Generate AI annotations with specified backend (`bedrock`, `ollama`, `restapi`) | None | `--ai-annotate ollama` |
| `--use-resource-names` | Label nodes with actual deployed resource names from Terraform plan | False | `--use-resource-names` |
| `--fontsize` | Font size for resource labels in points | `28` | `--fontsize 50` |
| `--iconsize` | Icon size in pixels | `128` | `--iconsize 200` |
| `--title` | Diagram title; overrides `title` in an annotation file | `Cloud Architecture Diagram` | `--title "Payments - Prod"` |
| `--planfile` | Pre-generated Terraform plan JSON | None | `--planfile plan.json` |
| `--graphfile` | Pre-generated Terraform graph DOT | None | `--graphfile graph.dot` |
| `--engine` | Infra engine binary: `terraform`, `tofu` (OpenTofu), or `auto` (detect) | `auto` | `--engine tofu` |
| `--mockcreds` | Plan with placeholder credentials (also tried automatically when credentials are missing). See [Draw prod without prod access](draw-any-environment.md) | False | `--mockcreds` |
| `--debug` | Enable debug output | False | `--debug` |

### `terravision visualise`

Generates a self-contained interactive HTML diagram with clickable resource nodes, metadata sidebar, and pan/zoom navigation. The diagram is rendered server-side using the same Graphviz engine as `draw`, so the layout is identical.

**See it live — interactive demos:**

- 🟧 [AWS demo](https://patrickchugh.github.io/terravision/demo-aws.html) — Wordpress on ECS Fargate with CloudFront, RDS, EFS
- 🟦 [Azure demo](https://patrickchugh.github.io/terravision/demo-azure.html) — VM scale set with load balancer and VNet
- 🟩 [GCP demo](https://patrickchugh.github.io/terravision/demo-gcp.html) — Core GCP networking and compute

Click nodes to inspect metadata, use the search box, or pan/zoom around to explore.

`visualise` needs the Terraform data behind each resource, so it works on Terraform code, a
pre-generated plan or a `tfdata.json` replay, but not on a [graph file](graph-format.md)
(`.tvg.json`), which has no attributes to inspect. For a graph file, use
`terravision draw --format svg`: the SVG embeds its icons, opens in any browser and can be placed
in an HTML page.

**Syntax:**
```bash
terravision visualise [OPTIONS]
```

**Common Options:**

| Option | Description | Default | Example |
|--------|-------------|---------|---------|
| `--source` | Source location (folder, Git URL, or JSON) | Current directory | `./path-to-your-terraform` |
| `--outfile` | Output filename (`.html` appended automatically) | `architecture` | `--outfile my-diagram` |
| `--workspace` | Terraform workspace | `default` | `--workspace production` |
| `--varfile` | Variable file (can use multiple times) | None | `--varfile prod.tfvars` |
| `--show` | Auto-open HTML in default browser | False | `--show` |
| `--simplified` | Generate simplified high-level diagram | False | `--simplified` |
| `--annotate` | Path to annotations YAML file | None | `--annotate custom.yml` |
| `--use-resource-names` | Label nodes with actual deployed resource names from Terraform plan | False | `--use-resource-names` |
| `--fontsize` | Font size for resource labels in points | `28` | `--fontsize 50` |
| `--iconsize` | Icon size in pixels | `128` | `--iconsize 200` |
| `--title` | Diagram title; overrides `title` in an annotation file | `Cloud Architecture Diagram` | `--title "Payments - Prod"` |
| `--planfile` | Pre-generated Terraform plan JSON | None | `--planfile plan.json` |
| `--graphfile` | Pre-generated Terraform graph DOT | None | `--graphfile graph.dot` |
| `--engine` | Infra engine binary: `terraform`, `tofu` (OpenTofu), or `auto` (detect) | `auto` | `--engine tofu` |
| `--mockcreds` | Plan with placeholder credentials (also tried automatically when credentials are missing). See [Draw prod without prod access](draw-any-environment.md) | False | `--mockcreds` |
| `--state` | Terraform state, to show deployed values in each resource's details panel (see below) | None | `--state state.json` |
| `--security` | Run a security scanner on the plan and mark its findings (see below): `auto`, `checkov` or `trivy` | None | `--security auto` |
| `--debug` | Enable debug output | False | `--debug` |

**Interactive features in the generated HTML:**

- **Click any resource or group container** (VPC, subnet, security group) to see its attributes in a slide-in sidebar: one list with each value, and under it, in a **code** box, how the Terraform code computes it (`count = var.x == "" ? 0 : 1`, `name = "app-${var.env}"`) when it is an expression rather than a literal
- **Search box** in the top-right to find resources by name and jump to them
- **Pan/zoom controls** plus mouse wheel zoom and click-drag pan
- **Pulsing flow dots** on connection edges showing data flow direction; clicking a resource draws its connections in bold navy with larger arrowheads, so they stand out from the rest
- **Related Resources** section in the sidebar — click to navigate to connected nodes (graph edges, green) or sibling resources of the same type (blue)
- **Copy/Expand buttons** on each metadata field for clipboard copy and full-text modal view
- **Escape key** closes the detail panel
- **Empty/computed fields** hidden by default with a "Show N fields" toggle

**Deployed values from state.** A plan shows ARNs, IDs and endpoints as "known after apply". Pass a state file and each resource's attribute list shows its real values, marked **deployed** (the rest marked **plan**). Where the state contradicts a value the plan states, both are shown, under **plan differs**: usually the code changed since the last apply. A **Differences** button lists everything that differs, in three groups:

- **Deployed, not in the code**: resources Terraform created that this code no longer has, or never had (deleted from the code without an apply, or deployed from another branch). They are listed, not drawn.
- **Deployed value differs from the code**: each attribute, with the code's value and the deployed one. The icon has a white tag with "≠" and the number of values.
- **In the code, not deployed**: the next apply would create these. The icon has a white tag with "+".

Each entry opens its resource, and the list can be saved as Markdown or CSV:

```bash
terraform state pull > state.json          # or: terraform show -json > state.json
terravision visualise --source ./infra --state state.json
```

The state is as of its last apply or refresh. To include settings changed by hand, run `terraform apply -refresh-only` first: it updates the state and leaves the resources alone. A resource created outside Terraform, in the console or by another tool, is in no state, so it cannot be listed. Values the code does not set, and values hidden as secrets, are not compared.

TerraVision never fetches state itself: you pull it with your own access. State holds secrets in plain text, so every value Terraform marks sensitive, and any attribute named like a secret (password, token, private key...), is replaced with `(sensitive)` before it reaches the page, also inside JSON text such as `container_definitions`. The page still holds deployed values, so share it with care. The MCP tool `generate_interactive_html` takes the same file as `statefile`.

**Security findings for review.** The scan is optional: leave `--security` out to draw the page alone. Asked for, it needs Checkov or Trivy installed, and stops with an error saying how to install one if neither is. `--security` runs an infrastructure-as-code scanner on the plan and puts its findings on the page: a warning sign (a triangle with "!") on each resource or box with findings, with the number of findings, coloured by the worst severity (red for critical through green for low; a white sign with a red border when the scanner gives no severity), a **Findings** tab in its details panel, and a **Security** button listing every finding, worst first, each linked to its resource.

```bash
pip install checkov            # or install Trivy: https://trivy.dev
terravision visualise --source ./infra --security auto
```

| Scanner | Strength | Limitation |
|---------|----------|------------|
| Checkov | Names each resource by its full Terraform address, so every finding lands on the right resource | Severity needs a Prisma Cloud API key; otherwise findings show as UNRATED |
| Trivy | Rates each finding LOW to CRITICAL | Reports resources from a plan without their module path, so a finding shows on every resource with that type and name |

**Passing findings on.** The Security and Differences lists each have **Save as Markdown** (a checklist for a ticket or an email) and **Save as CSV** (for a spreadsheet). Both work offline. With `--security` or `--state`, TerraVision also writes `<outfile>.findings.json` beside the page, for scripts and assistants, and says where:

```json
{
  "format_version": "1.0",
  "source": "trivy",
  "findings": [
    {
      "address": "aws_db_instance.orders",
      "drawn_on": ["aws_db_instance.orders"],
      "id": "AWS-0080",
      "title": "RDS encryption has not been enabled at a DB Instance level.",
      "severity": "HIGH",
      "link": "https://avd.aquasec.com/misconfig/aws-0080"
    }
  ],
  "differences": {
    "changed": [{"address": "aws_ecs_service.api", "attribute": "desired_count", "plan": 2, "deployed": 7}],
    "only_in_code": ["aws_sqs_queue.retries"],
    "only_in_state": [{"address": "aws_instance.bastion", "type": "aws_instance", "name": "bastion", "deployed": {"id": "i-0abc12345def67890"}}]
  }
}
```

`findings` is there only with `--security`, and `differences` only with `--state`. Findings are worst first. Schema: `https://patrickchugh.github.io/terravision/schemas/terravision-findings-1.0.schema.json`. The file can hold deployed values (IDs, ARNs), so share it with care.

`auto` uses Checkov when it is installed, else Trivy. The scanner runs on your machine like Graphviz and Terraform; nothing is sent anywhere. The MCP tool `generate_interactive_html` takes the same choice as `security`.

**Examples:**

```bash
# Basic usage
terravision visualise --source ./path-to-your-terraform

# Custom output filename and auto-open in browser
terravision visualise --source ./path-to-your-terraform --outfile my-arch --show

# From pre-generated plan files (no Terraform credentials needed)
terravision visualise --planfile plan.json --graphfile graph.dot --source ./path-to-your-terraform

# Simplified high-level diagram
terravision visualise --source ./path-to-your-terraform --simplified

# Replay from debug JSON for fast iteration
terravision visualise --source tfdata.json
```

The output is a single self-contained HTML file (~500KB-1.5MB) that works fully offline — no internet connection or external resources required.

### `terravision graphdata`

Exports resource relationships and metadata as JSON.

**Syntax:**
```bash
terravision graphdata [OPTIONS]
```

**Common Options:**

| Option | Description | Default | Example |
|--------|-------------|---------|---------|
| `--source` | Source location | Current directory | `./path-to-your-terraform` |
| `--outfile` | Output JSON filename (`.tvg.json` added if no `.json` extension; `.json` with `--show_services`) | `architecture.tvg.json` | `--outfile resources.json` |
| `--show_services` | Show only unique services list | False | `--show_services` |
| `--planfile` | Pre-generated Terraform plan JSON | None | `--planfile plan.json` |
| `--graphfile` | Pre-generated Terraform graph DOT | None | `--graphfile graph.dot` |
| `--engine` | Infra engine binary: `terraform`, `tofu` (OpenTofu), or `auto` (detect) | `auto` | `--engine tofu` |
| `--mockcreds` | Plan with placeholder credentials (also tried automatically when credentials are missing). See [Draw prod without prod access](draw-any-environment.md) | False | `--mockcreds` |

### `terravision mcp`

Runs TerraVision as a [Model Context Protocol](https://modelcontextprotocol.io) server so AI agents can generate diagrams from your Terraform themselves. Requires the optional extra: `pip install "terravision[mcp]"`.

**Syntax:**
```bash
terravision mcp [OPTIONS]
```

**Common Options:**

| Option | Description | Default | Example |
|--------|-------------|---------|---------|
| `--transport` | MCP transport to serve on | `stdio` | `--transport stdio` |
| `--output-dir` | Directory for generated diagrams | Current directory | `--output-dir ./diagrams` |

This is meant to be launched by an MCP client rather than run by hand — it speaks JSON-RPC on stdin/stdout. It exposes one tool per command: `generate_architecture_graph` (`graphdata`), `generate_diagram` (`draw`) and `generate_interactive_html` (`visualise`).

```bash
# Register with Claude Code
claude mcp add terravision -- terravision mcp
```

See the [MCP Server Guide](mcp-server.md) for client configuration, the full tool reference, and the credential-free setup.

---

## Usage Examples

### Local Terraform Directory

```bash
# Generate PNG diagram
terravision draw --source ./path-to-your-terraform

# Generate SVG diagram with custom name
terravision draw --source ./path-to-your-terraform --format svg --outfile my-architecture

# Use specific workspace
terravision draw --source ./path-to-your-terraform --workspace production

# Use variable files
terravision draw --source ./path-to-your-terraform --varfile prod.tfvars --varfile secrets.tfvars
```

### Remote Git Repositories

```bash
# Analyze entire repository
terravision draw --source https://github.com/user/terraform-repo.git

# Analyze specific subfolder
terravision draw --source https://github.com/user/terraform-repo.git//aws/vpc

# Analyze specific branch
terravision draw --source https://github.com/user/terraform-repo.git?ref=develop
```

### Multiple Output Formats

```bash
# Generate all formats
terravision draw --source ./path-to-your-terraform --format png --outfile arch-png
terravision draw --source ./path-to-your-terraform --format svg --outfile arch-svg
terravision draw --source ./path-to-your-terraform --format pdf --outfile arch-pdf

# Batch processing
for format in png svg pdf; do
  terravision draw --source ./path-to-your-terraform --format $format --outfile arch-$format
done
```

### Working with Annotations

```bash
# Use annotations file
terravision draw --source ./path-to-your-terraform --annotate custom-annotations.yml

# Annotations file will be auto-loaded if named terravision.yml in source directory
terravision draw --source ./path-to-your-terraform
```

See [annotations.md](annotations.md) for annotation file format.

### Export and Reuse Graph Data

```bash
# Export graph data
terravision graphdata --source ./path-to-your-terraform --outfile architecture.tvg.json

# Generate diagram from exported data (faster)
terravision draw --source architecture.tvg.json --format svg

# Show only services used
terravision graphdata --source ./path-to-your-terraform --show_services
```

### Debug Mode

```bash
# Enable debug output
terravision draw --source ./path-to-your-terraform --debug

# This creates tfdata.json which can be reused
terravision draw --source tfdata.json --format svg
```

### Run Limits

A run that has gone wrong stops with an error instead of working for hours. Two environment variables set the limits:

| Variable | Default | What it limits |
|---|---|---|
| `TV_MAX_NODES` | `10000` | Nodes the diagram may grow to when `count` and `for_each` resources are copied. A diagram that size is unreadable, so going over it almost always means a count was read wrongly |
| `TV_TIMEOUT_MINUTES` | `20` | Minutes TerraVision may spend building the graph once Terraform has finished. Terraform's own `init` and `plan` are not counted |

Set either to `0` to remove the limit. When a run stops, rerun it with `--debug` and attach the `tfdata.json` it writes to an issue, after replacing sensitive values (account IDs, domains, IP ranges, resource names) the same way everywhere.

---

## Output Formats

TerraVision supports all output formats provided by Graphviz. Use the `--format` option to specify your desired format.

### Common Formats

| Format | Description | Best For |
|--------|-------------|----------|
| `png` | Portable Network Graphics (default) | Documentation, wikis, presentations |
| `svg` | Scalable Vector Graphics | Web pages, scalable diagrams, editing |
| `pdf` | Portable Document Format | Reports, printing, professional docs |
| **`drawio`** | **Native draw.io / mxGraph XML — fully editable** | **Editing in draw.io, Lucidchart, or any mxGraph tool** |
| `jpg` / `jpeg` | JPEG image | Photos, web (lossy compression) |
| `gif` | Graphics Interchange Format | Simple graphics, animations |
| `bmp` | Windows Bitmap | Windows applications |
| `eps` | Encapsulated PostScript | Print publishing, LaTeX |
| `ps` / `ps2` | PostScript | Print publishing |
| `tif` / `tiff` | Tagged Image File Format | High-quality archival |
| `webp` | WebP format | Modern web (good compression) |
| `dot` | Graphviz DOT source | Further editing, custom rendering |
| `json` | Graphviz JSON with layout info | Advanced programmatic processing (note: different from `graphdata` output) |
| `xdot` | Extended DOT with layout | Advanced rendering applications |

For the complete list of supported formats, see the [Graphviz Output Formats documentation](https://graphviz.org/docs/outputs/).

**Note**: `--format json` produces Graphviz's internal JSON format with layout coordinates. For TerraVision's simple graph dictionary (just nodes and connections), use the `graphdata` command instead.
 
### Pre-Generated Plan Input

If you already have Terraform plan and graph output files (e.g. from a CI/CD pipeline), you can generate diagrams without running Terraform. This is useful when:

- Terraform runs in a separate pipeline step or environment
- Cloud credentials are not available in the diagram generation environment
- You want to generate diagrams from archived plan files

**Step 1: Generate plan and graph files** (in your Terraform environment):

```bash
cd /path/to/terraform
terraform init
terraform plan -out=tfplan.bin
terraform show -json tfplan.bin > plan.json
terraform graph > graph.dot
```

**Step 2: Generate diagrams** (no Terraform or cloud credentials needed):

```bash
# Draw diagram from pre-generated files
terravision draw --planfile plan.json --graphfile graph.dot --source ./path-to-your-terraform

# Export graph data from pre-generated files
terravision graphdata --planfile plan.json --graphfile graph.dot --source ./path-to-your-terraform --outfile resources.json

# Combine with other options
terravision draw --planfile plan.json --graphfile graph.dot --source ./path-to-your-terraform \
  --format svg --outfile my-architecture --annotate custom.yml
```

**Modules from your own `terraform init`.** To read module code, TerraVision uses the modules Terraform downloaded: those of its own `terraform init` run, or, with `--planfile`, those in the source folder's `.terraform/modules` from your `terraform init`. Modules from private registries and Git hosts, fetched with your `.terraformrc` or Git credentials, are therefore read without TerraVision needing access to them, and they are read in place, not copied. Only a module neither has is downloaded again, into `~/.terravision`.

**Saved copies and working offline.** A Git repository given as `--source`, and any module TerraVision downloads itself, is saved in `~/.terravision/module_cache`. Later runs ask its Git host for the latest commit and download only what changed. If the host cannot be reached within 5 seconds, as on an offline or air-gapped machine, the saved copy is used and a note says it may be out of date. TerraVision never asks for a password for this check. To draw with no network at all, pass a saved plan with `--planfile` and `--graphfile`: without them, `terraform init` may need the network for providers and modules.

**Requirements**:
- `--planfile` must be a JSON file from `terraform show -json` (not a binary `.tfplan` file)
- `--graphfile` must be a DOT file from `terraform graph`
- `--source` must point to the Terraform source directory (for HCL parsing)
- All three options (`--planfile`, `--graphfile`, `--source`) are required together

**Notes**:
- `--workspace` and `--varfile` are ignored when `--planfile` is used (a warning is printed)
- Terraform does not need to be installed when using `--planfile` mode
- The plan JSON must contain `resource_changes` with at least one resource

See [CI/CD Integration](cicd-integration.md) for pipeline examples using pre-generated plan files.

---

## Diagram Sizing

Control label font size and icon size across all output formats (PNG, SVG, PDF, draw.io, and HTML visualiser).

### CLI Flags

```bash
# Larger labels (default is 28pt)
terravision draw --source ./infra --fontsize 50

# Larger icons (default is 128px)
terravision draw --source ./infra --iconsize 200

# Both together
terravision visualise --source ./infra --fontsize 40 --iconsize 180
```

### YAML Annotation Fallback

If you prefer not to pass CLI flags every time, set defaults in your `terravision.yml`:

```yaml
format: 0.3
fontsize: 40
iconsize: 180
```

**Precedence:** CLI flag > YAML annotation > built-in default. A `--fontsize` flag always overrides the YAML value.

### How Scaling Works

When you increase `--fontsize`, TerraVision automatically adjusts:

- **Node width and height** scale linearly with font size so labels don't spill outside node boundaries
- **Node spacing** (`nodesep`, `ranksep`) scales with the square root of the font size ratio to avoid excessive whitespace
- **Cluster margins** (VPCs, subnets, security groups) scale linearly so labels stay inside group boundaries

These adjustments apply uniformly to all providers (AWS, Azure, GCP) and all output formats.

---

## Advanced Usage

### OpenTofu

TerraVision works with [OpenTofu](https://opentofu.org) as a drop-in alternative to Terraform — both share an identical CLI for the commands TerraVision relies on (`init`, `workspace`, `plan`, `show -json`, `graph`).

By default (`--engine auto`) TerraVision uses the `terraform` binary if it is on your `PATH`, falling back to `tofu` (OpenTofu) otherwise. Force a specific engine with `--engine`:

```bash
# Force OpenTofu
terravision draw --source ./path-to-your-terraform --engine tofu

# Force Terraform (skip autodetection)
terravision draw --source ./path-to-your-terraform --engine terraform
```

The `--engine` flag is available on `draw`, `visualise`, and `graphdata`. OpenTofu, like Terraform, must be a `v1.x` release.

You can also set the engine via the `TERRAVISION_ENGINE` environment variable (the `--engine` flag takes precedence when both are given). This is handy in CI or on OpenTofu-only hosts where no `terraform` binary is installed:

```bash
export TERRAVISION_ENGINE=tofu
terravision draw --source ./path-to-your-terraform
```

> **Terragrunt note:** when your source is a Terragrunt project, TerraVision tells Terragrunt to use the same binary it does, so `--engine` covers Terragrunt too. Without this, Terragrunt would use OpenTofu whenever it is on your `PATH` while TerraVision used Terraform, and reading the plan would fail with "plan files cannot be transferred between different Terraform versions". If you have already set `TG_TF_PATH` (or `TERRAGRUNT_TFPATH`), TerraVision leaves it alone, so pass a matching `--engine`.

### Multiple Environments

The diagram comes from the code and a variables file, not from a live account, so an environment does not need to exist to be drawn, and you need no access to the account it deploys to. See [Draw prod without prod access](draw-any-environment.md).

```bash
# Generate diagrams for different environments
terravision draw --source ./path-to-your-terraform --varfile dev.tfvars --outfile arch-dev
terravision draw --source ./path-to-your-terraform --varfile staging.tfvars --outfile arch-staging
terravision draw --source ./path-to-your-terraform --varfile prod.tfvars --outfile arch-prod
```

### Simplified Diagrams

For large infrastructures, generate high-level overview:

```bash
terravision draw --source ./path-to-your-terraform --simplified --outfile overview
```

The overview leaves out networks, subnets, security groups, IAM detail and configuration parts (Lambda layers, AgentCore gateway targets, endpoints and policies), bridging arrows through them. IAM is still shown, as counted icons in an IAM box ("IAM roles ×20" pointing at "IAM policies ×24" and at the resources that use a role), and several shared services of one type (ECR repositories, parameters) become one counted icon. Compute in a network with an internet gateway and no NAT gateway gets an arrow to the internet gateway, since the network's box that showed the route is gone. When a full diagram draws more than 60 resources, TerraVision suggests `--simplified` after drawing it.

The full diagram always draws every resource, however many there are of one type. It keeps them readable with boxes instead: two or more IAM roles in one box and two or more IAM policies in another, two or more shared services in a third, three or more Lambdas, DynamoDB tables or alarms in a box of their own, and any other type with 10 or more resources (EC2 instances, Fargate tasks, queues...) in its own box too. A single resource never gets a group box of its own. Three or more arrows between a box's members and one other box or resource are drawn as one thick line between them. Resources inside a network box (a subnet or VPC) stay there, since that shows where they run. Which resource uses which stays in the interactive HTML details.

### Amazon Bedrock AgentCore

AgentCore parts in Terraform (`aws_bedrockagentcore_*`) are drawn as one agent system in a "Bedrock AgentCore" box: the runtime points at the gateway, memory, code interpreter, browser and data it uses, and the gateway points at each target and on to the Lambda tool it calls. Every part is drawn in the full diagram; simplified mode leaves out configuration parts (a runtime's endpoint, a memory's strategy, gateway targets and rules, the token vault's key setting).

Runtime, Memory, Gateway, Identity (credential providers) and Observability (evaluators) each have their own icon. AWS's icon pack has a single AgentCore icon, so these are unofficial icons from [aws-agentcore-icons](https://github.com/mauliksoni/aws-agentcore-icons), to be replaced by official ones when AWS publishes them. Other AgentCore parts use the official AgentCore icon.

Many projects deploy the agent itself (runtimes, gateway, memory) with the AgentCore CLI and keep everything else in Terraform. TerraVision then reads the CLI's `agentcore/agentcore.json` (or `agentcore.json`), found in the source folder or a folder above it up to the repository root, and adds its runtimes, memories, gateways, gateway targets, credential providers, policy engines, evaluators, knowledge bases, harnesses, configuration bundles and MCP runtime tools, linked to the Terraform resources they use:

| Link | Found from |
|------|------------|
| Runtime → role | `executionRoleArn` |
| Runtime → table, topic, queue, bucket or function | an environment variable holding its name or ARN |
| Runtime → gateway, memory, other runtime | a gateway URL or memory ID in an environment variable, or the runtime's `connections` |
| Runtime → built-in browser or code interpreter | `connections` without an ARN, or `aws.browser.v1` / `aws.codeinterpreter.v1` in an environment variable |
| Runtime → model | `modelProvider` ("Amazon Bedrock", or an outside provider's API), with the model ID when an environment variable holds a Bedrock model ID |
| AgentCore Identity → Cognito user pool | a Cognito JWT authorizer, when the plan has one user pool |
| Gateway → target → Lambda tool | the target's `lambdaArn`; a `lambda` target's function, which the CLI deploys, is added |
| Gateway target → built-in tool | a `connector` target: "Web Search (built-in)", "Knowledge Bases (built-in)" |
| Gateway target → outside server | an `mcpServer` or `passthrough` endpoint, or an OpenAPI schema's server, drawn outside AWS by host name |
| Gateway target → credential provider | the target's `outboundAuth` |
| Memory, policy engine, configuration bundle → KMS key | `encryptionKeyArn` / `kmsKeyArn` |
| Knowledge base → bucket, gateway | an S3 data source's bucket, and its `gateway` |
| Evaluator → model, online evaluation → runtime | `llmAsAJudge` model, and the configuration's `agent` and `evaluators` |

Every diagram with an AgentCore runtime or gateway also shows AgentCore Identity, linked to each of them: AWS gives every runtime and gateway a workload identity there, and AgentCore Identity checks callers' tokens when a runtime or gateway uses a JWT authorizer, so it is then linked to the user pool too. It is the plan's `aws_bedrockagentcore_workload_identity` when there is one, otherwise an implied node, the way TerraVision adds the IAM and CloudWatch nodes (`AWS_AUTO_ANNOTATIONS`). The token vault's key setting (`aws_bedrockagentcore_token_vault_cmk`) is linked from AgentCore Identity and to the KMS key.

TerraVision also draws the people and places outside AWS that the infrastructure implies, so a diagram shows where requests come from without annotations: users signing in to a Cognito user pool or calling a Lambda function URL, and a workstation or server outside AWS for an IAM Roles Anywhere trust anchor (it trusts certificates held outside AWS). Like the users drawn for CloudFront and Route 53, they connect straight to the entry point; the Internet icon stands for the internet gateway connection. Name who they really are with a `terravision.yml` label, or let `--ai-annotate` suggest it.

Gateways and runtimes that speak MCP or A2A say so in their label ("AgentCore Gateway Tools (MCP)"), whether they come from `agentcore.json` or Terraform, and a Terraform gateway target with an `mcp_server` endpoint gets its outside server too. Tools that exist only in code (a Lambda's functions, the tool list in a schema file) are not drawn; their names are in the target's details in the interactive HTML, with the runtime's model provider, protocol, network mode and session timeouts.

Environment variable values are only matched against the plan, never copied into the diagram. The exceptions are AWS's own identifiers: Bedrock model IDs and the built-in tool IDs. An outside endpoint is shown by its host name only, and AWS-hosted endpoints (a Lambda function URL) are not drawn as outside servers. Set `TV_AGENTCORE` to a path to use another file, or to `off` to leave the agent layer out.

### Azure AI Foundry and Google Cloud agents

Agent platforms on Azure and Google Cloud are drawn the same way, from Terraform alone:

| | Azure | Google Cloud |
|---|---|---|
| Box | "Azure AI Foundry", inside the resource group: the AI account, its projects, model deployments, content filters and connections, and the older AI Foundry hubs | "Agent Platform": Vertex AI Agent Engine, Dialogflow, Customer Engagement Suite agents, Vertex AI Search apps and data stores, RAG corpora and model endpoints |
| Drawn when | there is a hub, project or model deployment, and at least two parts. A speech or vision account alone gets no box | there is an agent, and at least two parts |
| Arrows | the account to its projects, models and filters; a project to what it uses; a container app to the project or model it calls | an agent to its tools, data stores, models and the services it calls; a Cloud Run service to the agent it calls |
| Users | they open a container app with external ingress, or a web app; they call a project directly when no app in the diagram does | they open a Cloud Run service that is not internal, and talk to Dialogflow and Customer Engagement Suite agents; they call an Agent Engine directly when no app in the diagram does |
| Connections | a project connection becomes an arrow to the search service, database or storage it reaches. One to something outside your Terraform keeps its icon | |
| Permissions | each role assignment is a dashed arrow labelled with the role | a grant to a service account on a Cloud Run service, secret, search app or agent is a dashed arrow labelled with the role. A grant to anyone else (`allUsers`) stays an icon |

Users are only drawn at what nothing else in the diagram calls: with a load balancer, gateway or another app in front, that is the way in. To leave them out, list `tv_azurerm_users.users` or `tv_gcp_users_icon.users` under `remove:` in `terravision.yml`.

An Azure AI account is drawn with the icon of its `kind`: Azure AI Foundry, Azure OpenAI, Speech, Document Intelligence, Content Safety, Language, Translator or Vision. Agents defined outside Terraform (in the Foundry portal, an SDK or an Agent Development Kit project) are not read.

### AI-Powered Annotations

When you pass `--ai-annotate <backend>`, TerraVision uses an LLM to generate a `terravision.ai.yml` annotation file containing AI-suggested edge labels, titles, external actors, and flow sequences. The deterministic graph is never modified by the AI — all suggestions are written to the annotation file and merged with any existing `terravision.yml` at render time.

This replaces the old `refine_with_llm` behaviour, which modified the graph directly. The new approach is safer (the graph is byte-identical with or without `--ai-annotate`) and auditable (you can inspect `terravision.ai.yml` to see exactly what the AI suggested).

#### Choosing a backend

Three backends are supported. They produce equivalent output — pick the one that matches where you want the inference to run.

| Backend | Where inference runs | Authentication | Best for |
|---|---|---|---|
| `ollama` | Local Ollama server (default `http://localhost:11434`) | None | Air-gapped / private setups, dev iteration without cloud cost |
| `bedrock` | AWS Bedrock via `boto3` (Converse streaming API) | Standard AWS credential chain (env vars, `~/.aws/credentials`, IAM role, SSO) | AWS-native users; CI runners with an IAM role already attached |
| `restapi` | Any OpenAI-compatible `/v1/chat/completions` endpoint | Bearer token | OpenAI, Anthropic via LiteLLM, vLLM, LM Studio, OpenRouter, custom proxies |

```bash
# Local Ollama
poetry run terravision draw --source ./path-to-your-terraform --ai-annotate ollama

# AWS Bedrock (uses your default AWS credentials)
poetry run terravision draw --source ./path-to-your-terraform --ai-annotate bedrock

# Generic OpenAI-compatible endpoint
poetry run terravision draw --source ./path-to-your-terraform --ai-annotate restapi
```

#### Configuration

Backend behaviour is controlled by environment variables. Defaults are sensible for the common case so most users won't need to set anything.

**`bedrock`** — calls AWS Bedrock directly via `boto3`. Authentication uses the standard AWS credential chain, so anything that works for the `aws` CLI (env vars, `~/.aws/credentials`, IAM role, SSO) works here too. No infrastructure to deploy.

| Variable | Default | Description |
|---|---|---|
| `TV_BEDROCK_REGION` | `us-east-1` | AWS region the Bedrock Runtime client is created in |
| `TV_BEDROCK_MODEL_ID` | `us.anthropic.claude-haiku-4-5-20251001-v1:0` | Bedrock model id to invoke. Any Converse-compatible model works (Claude family, Nova, Llama, Mistral); cross-region inference profile ids are accepted as-is |

```bash
# Override the model and region
export TV_BEDROCK_REGION=eu-west-1
export TV_BEDROCK_MODEL_ID=us.anthropic.claude-sonnet-4-5-20250929-v1:0
poetry run terravision draw --source ./infra --ai-annotate bedrock
```

**`restapi`** — POSTs an OpenAI-compatible chat-completions request and parses the streamed SSE response. All three variables are required; preflight will fail fast if any is missing.

| Variable | Required | Description |
|---|---|---|
| `TV_RESTAPI_URL` | yes | Full URL including the `/v1/chat/completions` path |
| `TV_RESTAPI_KEY` | yes | Bearer token sent as `Authorization: Bearer <key>` |
| `TV_RESTAPI_MODEL` | yes | Model id passed through verbatim in the request payload |

Examples for common setups:

```bash
# OpenAI direct
export TV_RESTAPI_URL=https://api.openai.com/v1/chat/completions
export TV_RESTAPI_KEY=sk-...
export TV_RESTAPI_MODEL=gpt-4o-mini

# Anthropic via LiteLLM proxy (or any OpenAI-shim in front of Claude)
export TV_RESTAPI_URL=https://your-litellm-proxy.example/v1/chat/completions
export TV_RESTAPI_KEY=sk-litellm-...
export TV_RESTAPI_MODEL=claude-haiku-4-5

# Local vLLM / LM Studio
export TV_RESTAPI_URL=http://localhost:8000/v1/chat/completions
export TV_RESTAPI_KEY=not-needed
export TV_RESTAPI_MODEL=meta-llama/Llama-3.1-8B-Instruct

poetry run terravision draw --source ./infra --ai-annotate restapi
```

**`ollama`** — no environment variables. Server URL and model are configured per-provider via constants in `modules/config/cloud_config_<provider>.py`:

| Constant | Default | Description |
|---|---|---|
| `OLLAMA_HOST` | `http://localhost:11434` | Ollama server URL. Change to point at a remote Ollama instance |
| `OLLAMA_MODEL` | `llama3` | Model tag to invoke. Must already be pulled on the server (`ollama pull <model>`). Any installed model works — `llama3.1`, `mistral`, `qwen2.5`, etc. |

The constants are duplicated across the three provider configs (`cloud_config_aws.py`, `cloud_config_azure.py`, `cloud_config_gcp.py`); update all three if you want a consistent default regardless of which cloud provider is detected in the source.

**All backends** share two sampling settings:

| Variable | Default | Description |
|---|---|---|
| `TV_AI_TEMPERATURE` | `0` | Sampling temperature. Set it empty (`TV_AI_TEMPERATURE=`) or to `none` to leave it out of the request, for models that reject it |
| `TV_AI_MAX_TOKENS` | `10000` | Output token budget (`maxTokens` on Bedrock, `max_tokens` on REST APIs, or `max_completion_tokens` when the model asks for it, as OpenAI's GPT-5 and o-series models do). Raise it for reasoning models, which spend part of it thinking; lower it for models with a smaller output limit |

Some models do not accept a temperature at all, such as OpenAI's GPT models on Bedrock. When Bedrock or a REST endpoint rejects the request for that reason, TerraVision says so and retries once without it, so these models work without any setting.

#### How it works

1. TerraVision builds the graph deterministically (identical to a non-AI run)
2. The graph inventory + edges + project context (README, HCL comments, tags) are sent to the LLM, which returns YAML annotations
3. Every resource reference in the response is validated against the deterministic graphdict; references to non-existent nodes or edges are silently dropped before the file is written
4. The surviving annotations are written to `terravision.ai.yml` in the current directory, with a `generated_by` block recording the backend, model, and timestamp
5. If a user `terravision.yml` also exists, both files are merged (user file takes precedence)
6. The merged annotations are applied to the graph before rendering

### Two-File Model

TerraVision uses a two-file annotation model that separates AI-generated suggestions from your manual customizations:

| File | Purpose | Created By |
|------|---------|------------|
| `terravision.yml` | User-authored annotations | You (manually) |
| `terravision.ai.yml` | AI-generated annotations | TerraVision with `--ai-annotate <backend>` |

Both files use the same YAML schema (format 0.2). TerraVision finds `terravision.ai.yml` in the current directory or the Terraform source directory, and merges it with `terravision.yml` automatically at render time, with or without `--ai-annotate`. You never need to edit `terravision.ai.yml` by hand -- it is regenerated on each AI-enabled run.

**Precedence (highest to lowest):**

| Source | Priority | Example |
|--------|----------|---------|
| `--annotate <path>` (CLI flag) | Highest | Explicit path overrides everything |
| `terravision.yml` (user file) | Medium | Your manual edits always beat AI suggestions |
| `terravision.ai.yml` (AI file) | Lowest | AI suggestions apply only when no conflict exists |

This means you can let the AI generate a baseline annotation file, then selectively override specific labels, connections, or flows in your `terravision.yml` without losing the rest of the AI output.

### Flow Annotations

Flows describe named request paths through your architecture (e.g., "User Login", "Data Ingestion"). Each flow is a sequence of steps that map to resources in your diagram.

**Example `terravision.yml` with flows:**

```yaml
format: 0.2
title: Payment Processing Architecture

flows:
  payment_request:
    description: "Customer payment flow"
    steps:
      - node: Internet
        label: "1. Customer submits payment"
      - edge: [Internet, aws_api_gateway_rest_api.payments]
        label: "2. HTTPS POST /pay"
      - node: aws_lambda_function.process_payment
        label: "3. Validate and process"
      - edge: [aws_lambda_function.process_payment, aws_dynamodb_table.transactions]
        label: "4. Store transaction"
      - node: aws_sqs_queue.notifications
        label: "5. Queue confirmation"

  refund_flow:
    description: "Refund processing"
    steps:
      - node: aws_lambda_function.process_refund
        label: "1. Initiate refund"
      - edge: [aws_lambda_function.process_refund, aws_dynamodb_table.transactions]
        label: "2. Update transaction status"
```

**How flows render on diagrams:**

- Each step produces a small colored circle (badge) with the step number on the corresponding node or edge.
- A legend table is automatically generated at the bottom of the diagram listing each flow name, step number, and label.
- Step numbers are continuous across multiple flows. If "payment_request" uses steps 1-5, "refund_flow" continues from 6. This ensures every badge number on the diagram is unique.
- If a node appears in multiple flows, it displays a combined badge showing all step numbers (e.g., "3, 8").

**Generating flows with AI:**

When you use `--ai-annotate <backend>`, TerraVision can generate flow sequences automatically based on the architecture:

```bash
poetry run terravision draw --source ./path-to-your-terraform --ai-annotate ollama
```

The AI writes its suggested flows to `terravision.ai.yml`. To override a specific flow, define a flow with the same name in your `terravision.yml` -- the user version entirely replaces the AI version for that flow name.

See [annotations.md](annotations.md) for the full annotation file format and precedence rules.

---

## Resource Labelling

By default, TerraVision generates human-readable labels from the Terraform resource type and instance name (e.g. `aws_lambda_function.api` becomes "Lambda Function API"). Two flags let you switch to alternative labelling:

### `--use-resource-names`

Labels nodes with the actual deployed resource name from the Terraform plan — the `name` attribute as it would appear in your cloud console (e.g. `func-myapp-prod-weu-001`).

```bash
terravision draw --source ./infra --use-resource-names
```

Resources without a `name` attribute (or where the name is only known after apply) fall back to the default human-readable label.

### `--use-tf-names`

Labels nodes with the full Terraform resource address (e.g. `module.vpc.aws_subnet.public[0]`). Useful for debugging or mapping diagram nodes back to specific `.tf` resources.

```bash
terravision draw --source ./infra --use-tf-names
```

---

## Performance Tips

### Large Terraform Projects

1. **Use simplified mode** for overview diagrams:
   ```bash
   terravision draw --source ./path-to-your-terraform --simplified
   ```

2. **Export to JSON first**, then generate multiple variants:
   ```bash
   terravision graphdata --source ./path-to-your-terraform --outfile architecture.tvg.json
   terravision draw --source architecture.tvg.json --format png
   terravision draw --source architecture.tvg.json --format svg
   ```

3. **Use specific workspaces** to reduce scope:
   ```bash
   terravision draw --source ./path-to-your-terraform --workspace production
   ```

### Batch Processing

```bash
# Process multiple Terraform directories
for dir in terraform/*; do
  terravision draw --source $dir --outfile $(basename $dir)
done
```

---

## Common Workflows

### Daily Development

```bash
# Quick check of current infrastructure
terravision draw --show
```

### Code Review

```bash
# Generate diagram for PR review
terravision draw --source ./path-to-your-terraform --format svg --outfile pr-${PR_NUMBER}
```

### Documentation Updates

```bash
# Generate all formats for documentation
terravision draw --format png --outfile docs/images/architecture
terravision draw --format svg --outfile docs/images/architecture
```

### CI/CD Pipeline

```bash
# Generate diagram with build number
terravision draw --format svg --outfile architecture-${BUILD_NUMBER}
```

See [cicd-integration.md](cicd-integration.md) for complete CI/CD examples.

---

## Next Steps

- **[Annotations Guide](annotations.md)** - Customize your diagrams
- **[CI/CD Integration](cicd-integration.md)** - Automate diagram generation
- **[Troubleshooting](troubleshooting.md)** - Common issues and solutions
