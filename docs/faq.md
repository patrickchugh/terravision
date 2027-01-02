# Frequently Asked Questions

## About TerraVision

### What is TerraVision?

TerraVision is a free, open-source cloud architecture diagram tool for AWS, Azure and Google Cloud that works in both directions. Design to code: describe an architecture to your AI assistant, get a diagram with the official icons, then have the assistant write the Terraform for it. Code to diagram: point it at Terraform and get a diagram of what the code deploys. It runs entirely on your local machine and can keep your diagrams in sync with your code in CI. See the [cloud architecture diagram generator](cloud-architecture-diagram-generator.md) overview and [how it compares with other tools](alternatives.md).

### How is it different from `terraform graph`?

`terraform graph` outputs a raw dependency graph in Graphviz DOT format — technically accurate but not human-readable. TerraVision takes that raw graph as one input, enriches it with plan data and provider-specific layout rules, groups resources into VPCs/subnets/resource groups, applies official cloud icons, and produces a diagram you can actually put in front of a stakeholder.

### Is it free?

Yes. TerraVision is open source — see [LICENSE on GitHub](https://github.com/patrickchugh/terravision/blob/main/LICENSE).

### Can I use the diagrams in client documents and presentations?

Yes. TerraVision's AGPL-3.0 licence covers the software, not the diagrams you make with it, so you can use them in proposals, client documents, slides and books, commercially or not. The cloud icons belong to AWS, Microsoft and Google, which allow their use in architecture diagrams; follow their guidelines, such as not distorting or recolouring the icons.

---

## Security and Privacy

### Does TerraVision need cloud credentials?

**TerraVision itself does not.** It never calls any cloud API.

Terraform, which TerraVision runs to plan the code, needs credentials the provider accepts. They do **not** have to be for the account the code deploys to: read-only credentials for any account with the same provider, such as your own sandbox, are enough. You have three options:

1. **Run Terraform locally** with read-only credentials for any account with the same provider. The plan output stays on your machine.
2. **Use pre-generated plan files**: run `terraform plan` once (in a trusted environment), export the output, and pass it to TerraVision with `--planfile` and `--graphfile`. The diagramming step then needs no credentials at all. See [Pre-Generated Plan Input](usage-guide.md#pre-generated-plan-input).
3. **Use placeholder credentials**: `--mockcreds` gives Terraform made-up credentials, enough to plan most code. TerraVision also retries with them by itself when a plan fails only for lack of credentials. For Azure code this works on Linux only, which includes CI jobs and the Docker image. See [Draw prod without prod access](draw-any-environment.md).

The exception is code that reads from the target account, such as a data source looking up an existing VPC; see [Draw prod without prod access](draw-any-environment.md#when-the-target-account-is-still-needed).

### Does my Terraform code leave my machine?

**No.** TerraVision runs 100% client-side. Your `.tf` files, `.tfvars`, and plan output are parsed locally and never transmitted anywhere.

The only exception is when you opt into `--ai-annotate`, and even then the source code itself is not sent — see the next question.

### What data is sent to the LLM when I use `--ai-annotate`?

Only a compact summary:

- The **resource graph** — resource types (e.g. `aws_lambda_function`), logical names, and the edges between them
- **Lightweight metadata** — selected attributes like resource tags, labels, and port numbers that help the model generate useful connection labels and flow sequences

**Never sent:**

- Your `.tf` source code
- Variable values, secrets, access keys, or anything from your environment
- Plan state beyond the graph topology

The LLM response is written to `terravision.ai.yml` as a human-readable annotation file, which is merged on top of the deterministic graph at render time. You can inspect exactly what the AI suggested before it appears on your diagram. See the [Annotations Guide](annotations.md) for details.

**Where does the data go?** That depends on the backend you choose with `--ai-annotate`. With `ollama` it never leaves your machine. With `bedrock` it goes to AWS Bedrock in the region set by `TV_BEDROCK_REGION` (default `us-east-1`) and is bound by AWS's data-handling terms for that service. With `restapi` it goes wherever you've pointed `TV_RESTAPI_URL` — that's entirely your decision (OpenAI, an Anthropic-via-LiteLLM proxy, a self-hosted vLLM, etc.), so the destination's privacy policy is whatever you've configured.

### Can I audit what the AI changed?

Yes. The `terravision.ai.yml` file is a plain YAML file containing every AI-suggested label, title, external actor, and flow. The underlying graph (`graphdict`) is byte-identical with or without `--ai-annotate` — AI suggestions flow through the annotation layer only, never into the graph itself.

### Which LLM backends are supported?

- **Ollama** (local) — runs on your own machine, no data leaves it. Recommended for most users.
- **AWS Bedrock** — calls Bedrock directly via `boto3` using the standard AWS credential chain (env vars, `~/.aws/credentials`, IAM role, SSO). Region and model id are overridable via `TV_BEDROCK_REGION` and `TV_BEDROCK_MODEL_ID`.
- **REST API** (any OpenAI-compatible endpoint) — works with OpenAI, Anthropic-via-LiteLLM, vLLM, LM Studio, OpenRouter, or any custom proxy that speaks the OpenAI chat-completions schema. Configured via `TV_RESTAPI_URL`, `TV_RESTAPI_KEY`, and `TV_RESTAPI_MODEL`.

See the [AI-Powered Annotations](usage-guide.md#ai-powered-annotations) section of the Usage Guide for the full configuration table. You can also skip AI entirely and write your own `terravision.yml` by hand.

---

## Running TerraVision

### Can I run it fully offline?

Yes — once installed, TerraVision works without a network connection. The `visualise` HTML output is a single self-contained file with no external dependencies (fonts, JS libraries, and icons are all inlined), so you can open it offline too.

If you point `--source` at a Git URL, that clone obviously needs network access, but local directories don't.

### What versions of Terraform are supported?

Terraform **1.x** (v1.0.0 or later). OpenTofu is supported via the same binary interface. Terraform 0.x is not supported.

### Does it work with Terragrunt?

Yes, with auto-detection:

- **Single-module** (`terragrunt.hcl` in the source directory): delegated to `terragrunt init` / `terragrunt plan`, then `terraform show` / `terraform graph` in the cache directory.
- **Multi-module** (child directories with their own `terragrunt.hcl`): each module is planned independently, outputs merged with `module.<name>.` prefixes, and `dependency` blocks are parsed to inject cross-module edges.

Requires Terragrunt v0.50+ for unified `run-all` syntax.

### Does it support Terraform modules from private Git repos?

Yes. TerraVision uses your local Git credentials (SSH keys, `GIT_ASKPASS`, etc.), and Terraform module sources like `git::ssh://...` or private `github.com/...` URLs work as normal.

### Does it support OpenTofu?

Yes. OpenTofu's CLI is a drop-in replacement for the Terraform binary on PATH.

### Why does my diagram look different from my actual deployed infrastructure?

The graph is built from `terraform plan` output, which represents the *desired* state declared in your code. If your deployed infrastructure has drifted (manual changes in the console, another tool, etc.), the diagram reflects the code, not the drift. Run `terraform plan` yourself to see the same divergence.

To compare, pass the state to the interactive page: `terravision visualise --source ./infra --state state.json` (from `terraform state pull` or `terraform show -json`). Each resource then shows its deployed values beside the plan's, icons whose values differ are marked, and a **Differences** list shows every changed value, the resources that are deployed but not in the code, and the reverse. Run `terraform apply -refresh-only` first to include settings changed by hand. Resources created outside Terraform are in no state, so they are not found. See [Usage Guide](usage-guide.md#terravision-visualise).

---

### Can I draw infrastructure that doesn't exist yet, or an account I can't access?

Yes, to both. TerraVision draws from the Terraform code and a variables file, not from a live account or its state. It plans the code against empty local state, so the diagram shows what the code would deploy, whether or not any of it has been built. You need no access to any of the accounts the code deploys to: read-only credentials for any account with the same provider are enough, or none at all with a pre-generated plan.

```bash
terravision draw --source ./infra --varfile prod.tfvars --outfile architecture-prod
```

The exception is code that reads from the target account: a data source looking up an existing resource, `terraform_remote_state`, or a provider that assumes a role there. See [Draw prod without prod access](draw-any-environment.md).

---

### Can I draw dev, staging and prod from the same code?

Yes: one variables file per environment, one diagram each. Each diagram shows what that environment's variables make the code deploy, such as more zones, more servers or read replicas in prod.

```bash
terravision draw --source ./infra --varfile dev.tfvars --outfile architecture-dev
terravision draw --source ./infra --varfile prod.tfvars --outfile architecture-prod
```

Pass `--varfile` more than once to layer files, or `--workspace` to select a Terraform workspace. See [Draw prod without prod access](draw-any-environment.md).

---

## Output and Customization

### What output formats are supported?

All Graphviz formats (png, svg, pdf, jpg, gif, bmp, eps, webp, dot, xdot, json, tif…) plus native draw.io XML export (`--format drawio`). See [Output Formats](usage-guide.md#output-formats) for the full list.

### Can I edit the diagram afterwards?

Yes — export with `--format drawio` and open the result in [draw.io](https://app.diagrams.net/), [Lucidchart](https://www.lucidchart.com/), or any other mxGraph-compatible editor. Everything is editable: move nodes, change colours, add annotations, swap icons.

For SVG output, any vector editor (Illustrator, Inkscape, Figma) will open it.

### How do I add custom labels, external actors, or override connections?

Create a `terravision.yml` in your Terraform directory. See the [Annotations Guide](annotations.md) for the full schema.


### How do I embed diagrams in my docs site?

- Export as `svg` and include it like any image — it scales cleanly.
- Or use the interactive HTML from `terravision visualise` as an iframe or standalone page (see the [AWS](https://patrickchugh.github.io/terravision/demo-aws.html), [Azure](https://patrickchugh.github.io/terravision/demo-azure.html), and [GCP](https://patrickchugh.github.io/terravision/demo-gcp.html) demos for examples).

---

## Cloud Providers and Scope

### Which cloud providers are supported?

| Provider         | Status          | Resource types |
| ---------------- | --------------- | -------------- |
| **AWS**          | ✅ Full support | 450 types      |
| **Google Cloud** | ✅ Full support | 345 types      |
| **Azure**        | ✅ Full support | 287 types      |

The full list is on the [Node types](node-types.md) page.

### Can I use it for multi-cloud architectures?

TerraVision draws one cloud provider per diagram. For a multi-cloud system, make one diagram per cloud.

### Can I add support for a new service or resource type?

Most services need no special handling — the baseline Terraform graph plus icon mapping produces an accurate diagram. If you find a resource rendering incorrectly, [open an issue](https://github.com/patrickchugh/terravision/issues/new/choose) with the Terraform that shows the problem. Pull requests are accepted only from invited collaborators; see the [Contributing Guide](CONTRIBUTING.md).

---

## CI/CD

### Do I need cloud credentials in my CI job that generates diagrams?

No, if you use `--planfile` and `--graphfile`. Run `terraform plan` in a trusted job with credentials, export the plan and graph, then pass them to `terravision draw` in a separate credential-free step. See the [CI/CD Integration Guide](cicd-integration.md) for GitHub Actions, GitLab, Jenkins, and Azure DevOps examples.

### Is there an official GitHub Action?

Yes — [patrickchugh/terravision-action](https://github.com/patrickchugh/terravision-action) installs TerraVision and Graphviz for you.

### Is there an official Docker image?

Yes — `patrickchugh/terravision:latest` on Docker Hub. Includes Terraform via `tfenv` so you can pin a Terraform version at runtime with `-e TFENV_TERRAFORM_VERSION=1.9.8`.

---

## Troubleshooting

### "dot command not found"

Graphviz isn't installed. See [Troubleshooting → Graphviz Not Found](troubleshooting.md).

### "terraform plan" fails inside TerraVision

TerraVision runs `terraform init` and `terraform plan` using your normal Terraform setup, so a plan failure inside TerraVision means the plan would fail outside it too. Run `terraform plan` yourself to debug, then retry. If it fails only because there are no cloud credentials, `--mockcreds` plans with placeholder ones (TerraVision tries this by itself when it sees a credentials error). If plan succeeds but TerraVision still fails, that's a TerraVision bug — please open an issue.

### My diagram is too large / unreadable

The full diagram shows every resource, but boxes many of one kind (IAM roles, IAM policies, and any type with 10 or more icons outside a network box) and draws one line between two boxes instead of many arrows. Try `--simplified` to collapse networking infrastructure and summarise repeated resources ("IAM roles ×20"); TerraVision suggests it above 60 resources. For very large projects, generate per-module diagrams:

```bash
terravision draw --source ./path-to-your-terraform/modules/vpc --outfile arch-vpc
terravision draw --source ./path-to-your-terraform/modules/app --outfile arch-app
```

### More issues

See the [Troubleshooting Guide](troubleshooting.md) for a longer list of common problems and solutions.

---

## Still stuck?

- Open an [issue on GitHub](https://github.com/patrickchugh/terravision/issues)
- Ask on [GitHub Discussions](https://github.com/patrickchugh/terravision/discussions)
