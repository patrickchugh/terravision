# TerraVision Graph Format (TVG)

TerraVision can draw a professional cloud architecture diagram from a plain JSON file, with no Terraform code and no cloud credentials. This is the fastest way for a person or an AI agent to get a diagram that uses the official AWS, Azure and GCP icon sets and industry-standard grouping (VPCs, subnets, resource groups, regions, zones).

Schema: `https://patrickchugh.github.io/terravision/schemas/terravision-graph-1.0.schema.json`

## The format in one paragraph

A TVG file is a JSON object. Each key is a **node address**, `<type>.<name>`, where `<type>` is a Terraform resource type such as `aws_lambda_function`, `azurerm_key_vault` or `google_cloud_run_service`, and `<name>` is any label you like. Each value is the **list of node addresses that node connects to or contains**. That is the whole format.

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

Render it:

```bash
terravision draw --source architecture.tvg.json --format svg     # also png, pdf, dot, drawio
terravision draw --source architecture.tvg.json --title "Order Platform - Production"
```

Only Graphviz and Git are required for this mode, the same minimum as every TerraVision command. Terraform is not invoked and does not need to be installed.

## File extension

Save TVG files with the `.tvg.json` extension, for example `architecture.tvg.json`. It is still a JSON file, so every editor and JSON tool handles it, and the `.tvg` part marks it as a TerraVision Graph. TerraVision also accepts any other file ending in `.json`. `terravision graphdata` and the MCP `render_graph` tool both write `.tvg.json` files.

## Rules

1. **Node address** = `<type>.<name>`. The type picks the icon. See [node-types.md](node-types.md) for the full list; unknown types, including misspelt ones, get a generic icon for their provider without any error. Pick the specific type where Terraform has a generic one, because a graph file carries no attributes to refine it:

    | For | Use | Not |
    |---|---|---|
    | Application / Network Load Balancer | `aws_alb`, `aws_nlb` | `aws_lb` (generic Elastic Load Balancing icon) |
    | ECS on Fargate | `tv_aws_ecs_fargate` | `aws_ecs_service` (generic ECS icon) |
    | RDS by engine | `aws_rds_postgres`, `aws_rds_mysql`, `aws_rds_sqlserver`, `aws_rds_oracle`, `aws_rds_mariadb`, `aws_rds_aurora` | `aws_db_instance` (generic RDS icon) |
    | EKS cluster | `tv_aws_eks_service` | `aws_eks_cluster` (draws EC2 instances) |

2. **Connections vs containment.** If the source node is a container, its targets are drawn *inside* it. Otherwise an arrow is drawn from source to target. Container types:
    - AWS: `aws_vpc`, `aws_subnet`, `tv_aws_az`, `aws_security_group`, `aws_autoscaling_group`, `aws_appautoscaling_target`, `tv_aws_group`, `tv_aws_account`, `tv_aws_region`, `tv_aws_onprem`
    - Azure: `azurerm_resource_group`, `azurerm_virtual_network`, `azurerm_subnet`, `tv_azurerm_group`, `tv_azurerm_region`, `tv_azurerm_zone`, `tv_azure_onprem`, `tv_azure_entra` (Microsoft Entra ID: its users, groups, app registrations, service principals and policies, `azuread_*`, which belong to the tenant rather than a resource group; managed identities, `azurerm_user_assigned_identity`, stay in their resource group)
    - GCP: `google_project`, `google_compute_network`, `google_compute_subnetwork`, `google_container_cluster`, `google_container_node_pool`, `google_compute_instance_group`, `google_compute_firewall`, `tv_gcp_region`, `tv_gcp_zone`, and the `tv_gcp_*` group boxes in rule 5

    Some of these read like single services but are boxes: "`google_container_cluster.gke` → `google_sql_database_instance.db`" draws Cloud SQL *inside* a GKE box, and an autoscaling group or security group contains its instances. To show a connection to one of them, point the arrow at a node inside it. On GKE, `tv_gcp_k8s_pod` is such a box too; draw a workload or pod as an icon with `tv_gcp_k8s_workload.<name>`, inside its node pool.
3. **Leaf nodes** that only appear as targets may be left out as keys; they are drawn as nodes with no outgoing connections. Listing them with `[]` is equivalent, and is the complete form that `terravision graphdata` writes. When a node has numbered copies, target the copies (`aws_subnet.private~1`): an unnumbered name next to its numbered copies can be drawn as an extra, separate node.
4. **Numbered copies.** Append `~1`, `~2`, ... to make distinct instances that share a name, typically one per availability zone.
5. **External actors.** Use pseudo-types: `tv_aws_users`, `tv_aws_internet`, `tv_aws_mobile_client`, `tv_aws_server`, `tv_aws_database` and `tv_aws_client` (a server, database or workstation outside AWS: in a hybrid design they sit in a `tv_aws_onprem` data centre box with its router, an `aws_customer_gateway`), `tv_aws_iot_sensor` (a device or sensor on site), AWS's general icons for things Terraform does not create (`tv_aws_user`, `tv_aws_authenticated_user`, `tv_aws_office_building`, `tv_aws_servers`, `tv_aws_email`, `tv_aws_document`, `tv_aws_git_repository`, `tv_aws_source_code`, `tv_aws_generic_application`, `tv_aws_management_console`, `tv_aws_camera`, `tv_aws_chat`, `tv_aws_logs`, `tv_aws_metrics`, `tv_aws_alert` and the rest of the `tv_aws_*` list in the node types), `tv_aws_onprem`, `tv_azurerm_users`, `tv_azurerm_internet`, `tv_azure_onprem`, `tv_gcp_users_icon`, `tv_gcp_internet`. Azure and GCP have the same on-site actors: `tv_azurerm_server`, `tv_azurerm_database`, `tv_azurerm_client` and `tv_azurerm_iot_device` in a `tv_azure_onprem` box with its `azurerm_local_network_gateway`, and `tv_gcp_server`, `tv_gcp_database`, `tv_gcp_client` and `tv_gcp_iot_device` in a `tv_gcp_onprem` box. For GCP, `tv_gcp_users`, `tv_gcp_onprem` and `tv_gcp_external_saas` are group boxes that contain other nodes (like a VPC), not single icons; the internet is the icon `tv_gcp_internet`. Draw a third-party API or SaaS as a `tv_gcp_server` inside a `tv_gcp_external_3p` or `tv_gcp_external_saas` box, which draws outside the Google Cloud frame.
6. **Regions and zones.** `tv_aws_region.<name>`, `tv_aws_az.<name>`, `tv_azurerm_region.<name>`, `tv_azurerm_zone.<name>`, `tv_gcp_region.<name>`, `tv_gcp_zone.<name>` are containers. On Azure a region holds VNets or hubs; a resource group is not regional, so draw it inside a region only when all of its resources are there.
7. **Modules.** A `module.<modname>.` prefix, as `terravision graphdata` writes it, is accepted but draws no module boundary; leave it out when writing a graph by hand.
8. **One provider per graph.** The diagram's cloud frame (AWS Cloud, Azure, Google Cloud) and its drawing conventions come from the resource type prefixes. A graph that mixes `aws_*`, `azurerm_*` and `google_*` resources (including their `tv_*` actors) is rejected with an error; draw one diagram per provider.
9. **Labels and title.** Names are prettified automatically (`aws_db_instance.postgres~1` becomes "DB Instance Postgres"). Use lowercase snake_case names: hyphens and capitals are mangled (`Orders-Table` becomes "Orders"). A `label` of your own replaces the whole text, so keep the kind of resource in it ("Orders API Function", not "Orders API"): many readers do not know every icon. Pass `--use-tf-names` to label with the raw address instead. The graph cannot carry a title; pass `--title` (or `title` to the MCP tools), otherwise the heading is "Cloud Architecture Diagram".
10. **Flows.** Numbered steps drawn as badges, with a legend, show how a request or data moves. Pass `flows` to the MCP tools, or put a `flows:` section in a YAML file and pass `--annotate <file>`: `{"order": {"description": "A customer places an order", "steps": [{"resource": "tv_aws_users.users", "detail": "Customer opens the app"}, {"resource": "aws_alb.api~1 -> tv_aws_ecs_fargate.app~1", "detail": "Request routed to a task"}]}}`. A step names a node, or an arrow as `<node> -> <node>` in either direction; name the numbered copy (`aws_alb.api~1`), never the bare name. Steps on containers, missing nodes or missing arrows draw no badge and come back as warnings. For a graph, an annotation file may hold every section except `add`, `remove` and `disconnect`, which change the graph's structure and belong in the graph itself: `connect` only labels existing arrows (rule 11), and `update` only sets attributes on existing nodes. Give networks and subnets realistic CIDR ranges, shown in their box labels, with `attributes` in `render_graph` (`{"aws_subnet.public~1": {"cidr_block": "10.0.1.0/24"}}`) or `update:` in the annotation file. Add flows when the user asks how requests, data or events move; otherwise deliver the plain diagram, explain the flow in your reply, and end by offering to add it as numbered steps. Flow order: some MCP clients sort object keys before your server receives them, so flows may arrive in alphabetical order of their names rather than the order you wrote them. Steps within a flow always keep their order. To get the right numbering, put the whole path in one flow, or prefix flow names in the order a reader should follow: "1_page_load", "2_api_request", "3_egress".
11. **Edge labels.** A few words on an arrow say what the connection does ("Reads secrets", "Publishes events"). Pass `edge_labels` to the MCP tools as `{"tv_aws_ecs_fargate.app~1 -> tv_aws_rds_sqlserver.db": "Reads orders"}`, or on the command line put them in the annotation file's `connect:` section (`connect: {tv_aws_ecs_fargate.app~1: [{tv_aws_rds_sqlserver.db: Reads orders}]}`). Either direction names the arrow. A label never adds an arrow: one on a missing arrow, or an arrow to a container, is not drawn and comes back as a warning. Add labels when the user asks what the connections do; otherwise offer them together with flows after delivering the diagram.

## Drawn as written

TerraVision draws a graph file as written. Unlike a diagram from Terraform code, nothing is added, moved, grouped or merged for you. A few drawing rules still apply and explain most surprises:

- **Shared services have no arrows.** Arrows to or from these types are not drawn, because almost everything talks to them and the lines would cover the diagram:
    - AWS: `aws_cloudwatch_log_group`, `aws_ecr_repository`, `aws_acm_certificate`, `aws_kms_key`, `aws_ssm_parameter`, `aws_efs_file_system`, `aws_eip`
    - Azure: `azurerm_key_vault`, `azurerm_monitor`, `azurerm_log_analytics_workspace`, `azurerm_container_registry`, `azurerm_storage_account`
    - GCP: `google_kms_key_ring`, `google_logging_project_sink`, `google_monitoring_dashboard`, `google_container_registry`, `google_secret_manager_secret`

    List them in `tv_aws_group.shared_services`, `tv_azurerm_group.shared_services` or `tv_gcp_logical_group.shared_services` to draw them together in a Shared Services box. One that stands in no box keeps its arrows, so it never floats unconnected. A few source types, such as `aws_ecs_service` and `aws_alb`, keep their arrows to a shared service.

    Arrows from an Azure identity (`azurerm_user_assigned_identity`, `azuread_service_principal`, `azuread_group`, `azuread_user`) are permissions: they are drawn dashed, and drawn even into a shared service, where most grants point. Draw a role assignment as such an arrow, from the identity to what it may use, labelled with the role through `edge_labels` (`"azurerm_user_assigned_identity.app -> azurerm_key_vault.secrets": "Key Vault Secrets User"`), not as an `azurerm_role_assignment` node, whose name is a GUID. From Terraform, TerraVision does this for you: a role assignment, group membership or app role assignment becomes a dashed, labelled arrow, from the resource itself when the principal is its system-assigned identity.
- **Arrows to a container are not drawn.** `aws_lambda_function.fn → aws_vpc.main` shows nothing; point at a node inside the container.
- **Peerings are lines between networks.** `aws_vpc_peering_connection`, `azurerm_virtual_network_peering` and `google_compute_network_peering` draw as a line between two network boxes, not as an icon. List the peering in its own network and have it list the network it connects to: `"aws_vpc.a": ["aws_subnet.a", "aws_vpc_peering_connection.a_to_b"]`, `"aws_vpc_peering_connection.a_to_b": ["aws_vpc.b"]`.
- **A node sits in one container.** Each node name is drawn once, in one box, so the same name cannot be listed in two containers. A resource that spans several containers (one per subnet or zone) needs a numbered copy in each: `aws_alb.web~1` in `aws_subnet.public~1`, `aws_alb.web~2` in `aws_subnet.public~2`, with arrows pointing at the copies. A resource in a single subnet is listed in that subnet only, the innermost box it belongs to: the network, resource group or project around the subnet already holds it through nesting, so do not list it there too. When a warning says a node is listed in two boxes, give it numbered copies if the boxes sit side by side, and keep only the inner listing if one box is inside the other.
- **Network-attached services go in their subnet.** Draw a managed service inside the subnet it attaches to: a Lambda function in a VPC, an Azure Function or App Service with VNet integration (in its integration subnet), a Cloud Run service with Direct VPC egress. Private endpoints, VPC endpoints and Private Service Connect endpoints go in the subnet that holds them. Keep a service at the resource group, project or top level only when it has no network attachment, and never leave a subnet empty that the design says is used.
- **Arrows follow the real path.** When traffic passes through something in the graph (`azurerm_private_endpoint`, `aws_vpc_endpoint`, a Private Service Connect endpoint, a NAT gateway, proxy, firewall or load balancer), draw source → intermediary → destination and leave out the direct source → destination arrow, which would show a route that does not exist: `azurerm_function_app.api` → `azurerm_private_endpoint.sql` → `azurerm_mssql_server.sql`, not also `azurerm_function_app.api` → `azurerm_mssql_server.sql`. Flow steps name the same hops.
- **Zones follow the cloud.** On AWS a subnet belongs to one availability zone (`tv_aws_az` holds `aws_subnet`), so a resource that spans zones gets one numbered copy in each zone's subnet: load balancers, NAT gateways, ECS or EC2 tiers and Multi-AZ databases (`aws_alb.web~1` in `aws_subnet.public~1`, `aws_alb.web~2` in `aws_subnet.public~2`), with arrows pointing at the copies. On Azure and GCP a subnet spans the region's zones: draw zone-redundant or regional services (Application Gateway, NAT gateway, load balancers, managed instance groups) once in their subnet, and put per-zone instances in `tv_azurerm_zone` or `tv_gcp_zone` boxes inside the subnet.
- **Two-way connections draw one line with an arrowhead at each end.** If A lists B and B lists A, that is the line drawn. Otherwise list the main direction of flow only.
- **Nesting is literal.** Edge services (CloudFront, Route 53, API Gateway, WAF) and external actors stay wherever you nest them, so keep them at the top level rather than inside a VPC or subnet. Containers with nothing in them are not drawn.

## Full examples

| Example | Provider | File |
|---|---|---|
| Three-tier web app: CloudFront with an S3 site, ALB, an EC2 Auto Scaling group across two AZs, Aurora PostgreSQL, ElastiCache, S3 gateway and Secrets Manager interface endpoints | AWS | [three-tier-web.tvg.json](https://github.com/patrickchugh/terravision/blob/main/examples/graphs/three-tier-web.tvg.json) |
| Event-driven orders with Lambdas in a VPC: API Gateway with WAF and Cognito, SQS and SNS through interface endpoints, a DynamoDB gateway endpoint, Kinesis and Firehose to S3, Glue, Athena | AWS | [aws-event-driven.tvg.json](https://github.com/patrickchugh/terravision/blob/main/examples/graphs/aws-event-driven.tvg.json) |
| Hybrid multi-account network: an on-premises data centre (`tv_aws_onprem` holding `tv_aws_client`, `tv_aws_server` and the customer gateway) on Direct Connect, a Direct Connect gateway and a backup VPN to a Transit Gateway; inspection and egress VPCs; spoke VPCs in their own accounts | AWS | [aws-multi-account-network.tvg.json](https://github.com/patrickchugh/terravision/blob/main/examples/graphs/aws-multi-account-network.tvg.json) |
| Three-tier web app: Front Door with WAF, Application Gateway, Container Apps across two zones, Azure SQL via private endpoint, NAT gateway | Azure | [azure-three-tier.tvg.json](https://github.com/patrickchugh/terravision/blob/main/examples/graphs/azure-three-tier.tvg.json) |
| Customer portal: Front Door over Private Link to App Service, Function Apps in VNet integration subnets, private endpoints for SQL, Service Bus, Blob Storage and Redis, a NAT gateway | Azure | [azure-web-app.tvg.json](https://github.com/patrickchugh/terravision/blob/main/examples/graphs/azure-web-app.tvg.json) |
| Three-tier web app: HTTPS LB with Cloud Armor and a backend bucket, a regional managed instance group across two zones with an autoscaler and autohealing, Cloud SQL, Memorystore, Cloud NAT | GCP | [gcp-three-tier.tvg.json](https://github.com/patrickchugh/terravision/blob/main/examples/graphs/gcp-three-tier.tvg.json) |
| Serverless API: HTTPS LB with Cloud Armor, Cloud Run and Cloud Functions with Direct VPC egress, Private Service Connect for Cloud SQL and Google APIs, Pub/Sub with Eventarc, BigQuery | GCP | [gcp-serverless-api.tvg.json](https://github.com/patrickchugh/terravision/blob/main/examples/graphs/gcp-serverless-api.tvg.json) |

## Why not Mermaid?

Mermaid draws boxes and arrows. It has no notion of the AWS, Azure or GCP icon sets, of VPC and subnet nesting, or of the layout conventions cloud architects expect. TerraVision produces the diagram a cloud architect would draw by hand, from a JSON file an LLM can emit in one shot.

That advantage only applies to cloud infrastructure. For sequence diagrams, flowcharts, class or ER diagrams, code structure or anything that is not AWS, Azure or GCP resources, Mermaid or a similar tool remains the right choice.

## Getting the graph from real infrastructure instead

If you have Terraform, `terravision graphdata --source ./tf --outfile architecture.tvg.json` exports the real graph in exactly this format, so the same tooling works for diagrams of what is actually deployed.
