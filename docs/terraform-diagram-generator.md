---
title: Terraform Diagram Generator (Terraform to architecture diagram)
description: Generate a cloud architecture diagram from Terraform code. TerraVision reads terraform plan and draws AWS, Azure and GCP resources with official icons. Free, open source, runs locally and in CI.
---

# Terraform Diagram Generator

TerraVision turns Terraform code into a cloud architecture diagram. It reads the output of `terraform plan`, works out which resources connect to or sit inside which, and draws them with the official AWS, Azure and Google Cloud icons. Because the diagram comes from the plan, it shows what the code deploys, not an approximation of it.

<iframe src="../assets/diagrams/wordpress-fargate-flows.html" title="WordPress on Amazon ECS Fargate, drawn from Terraform by TerraVision, with a numbered request flow" style="width:100%;height:640px;border:1px solid #d0d7de;border-radius:6px" loading="lazy"></iframe>

*WordPress on ECS Fargate, drawn from [its Terraform](https://github.com/patrickchugh/terraform-examples/tree/main/aws/wordpress_fargate) with a numbered flow from an [annotation file](assets/diagrams/wordpress-fargate-flows.annotations.yml). Scroll to zoom into any icon, drag to pan, and click a resource to see its settings. [Open it full screen](assets/diagrams/wordpress-fargate-flows.html), or download the [SVG](assets/diagrams/wordpress-fargate-flows.svg).*

## How do I generate an architecture diagram from Terraform?

```bash
pipx install terravision

# from a local folder
terravision draw --source ./infrastructure

# from a Git repository (note the // before a subfolder)
terravision draw --source https://github.com/patrickchugh/testcase-bastion//examples

# as an editable draw.io file
terravision draw --source ./infrastructure --format drawio
```

You need Graphviz, Git and Terraform installed. Full steps: [Installation](installation.md).

## How is this different from `terraform graph`?

`terraform graph` prints a raw dependency graph that is accurate but hard to read. TerraVision takes that graph, adds the plan data, groups resources into VPCs, subnets and resource groups, applies the official cloud icons, and produces a diagram you can put in front of a stakeholder.

## Does it work with modules, Terragrunt and OpenTofu?

Yes. Modules are resolved through `terraform plan`, including modules from Git. Single-module and multi-module Terragrunt projects are detected automatically. OpenTofu works as a drop-in replacement for the Terraform binary.

## Can I draw infrastructure that isn't built yet, or an account I can't access?

Yes. The diagram comes from the code and a variables file, not from a live account, so nothing needs to be deployed, and you need no access to any of the accounts the code deploys to. Draw production without production credentials, or dev, staging and prod from the same code:

```bash
terravision draw --source ./infrastructure --varfile prod.tfvars --outfile architecture-prod
```

See [Draw prod without prod access](draw-any-environment.md).

## Does it need cloud credentials?

TerraVision itself never calls a cloud API. Terraform needs credentials to run `terraform plan`, but read-only credentials for any account with the same provider will do; they do not have to be for the account the code deploys to. For code that looks nothing up in the account, `--mockcreds` plans with placeholder credentials, and TerraVision tries them by itself when a plan fails only for lack of credentials. To keep the diagram step credential-free, run the plan once in a trusted environment and pass the result in with `--planfile` and `--graphfile`. See [Pre-Generated Plan Input](usage-guide.md#pre-generated-plan-input).

## Can I paste Terraform into an AI tool instead?

You can, but there are two problems. An AI model reading pasted Terraform chooses what to draw and can miss or invent resources. And pasting infrastructure code, or worse a state file, into a hosted tool sends it to a third party: Terraform state can hold secrets such as database passwords and access keys in plain text, which is against security policy in most organisations. TerraVision reads the plan on your own machine and uploads nothing. TerraVision parses the plan itself. If you use it through an AI assistant, the assistant calls TerraVision on your Terraform folder and the diagram still comes from the plan. See [Use with AI assistants](ai-assistants.md).

## How do I keep the diagram in sync with the code?

Use the [TerraVision GitHub Action](cicd-integration.md) to redraw the diagram on every change. A `terravision.yml` file next to the Terraform keeps your title, labels and numbered flows across every regeneration.

## Will the diagram show drift?

No. The diagram shows the desired state declared in your code. Resources created by hand in the console, or changed outside Terraform, do not appear. Tools that scan a live cloud account show deployed state instead; see [how they compare](alternatives.md#terravision-vs-live-cloud-scanners-hava-cloudviz-holori).

## Can I go the other way, from a diagram to Terraform?

Yes. Design the architecture with an AI assistant and have it write the Terraform, then use this page's workflow to verify the result. See [diagram to Terraform](diagram-to-terraform.md).

## Related

- [AI cloud architecture diagram generator](ai-cloud-architecture-diagram-generator.md)
- [Cloud architecture diagram generator](cloud-architecture-diagram-generator.md)
- [AWS](aws-architecture-diagram-generator.md), [Azure](azure-architecture-diagram-generator.md) and [Google Cloud](gcp-architecture-diagram-generator.md) diagram generators
