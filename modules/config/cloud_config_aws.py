# AWS Cloud Configuration for TerraVision
# Provider: Amazon Web Services (aws provider)
# Architecture: VPC > Availability Zones > Subnets > Resources

from modules.config.resource_handler_configs_aws import RESOURCE_HANDLER_CONFIGS

# Provider metadata
PROVIDER_NAME = "AWS"
PROVIDER_PREFIX = ["aws_"]
ICON_LIBRARY = "aws"

# Any resource names with certain prefixes are consolidated into one node
AWS_CONSOLIDATED_NODES = [
    {
        "aws_route53": {
            "resource_name": "aws_route53_record.route_53",
            "import_location": "resource_classes.aws.network",
        }
    },
    {
        "aws_cloudwatch_log": {
            "resource_name": "aws_cloudwatch_log_group.cloudwatch",
            "import_location": "resource_classes.aws.management",
        }
    },
    {
        "aws_cloudwatch_event": {
            "resource_name": "aws_cloudwatch_event_rule.eventbridge",
            "import_location": "resource_classes.aws.integration",
        }
    },
    {
        "aws_sns_topic": {
            "resource_name": "aws_sns_topic.sns",
            "import_location": "resource_classes.aws.integration",
        }
    },
    {
        "aws_api_gateway": {
            "resource_name": "aws_api_gateway_integration.gateway",
            "import_location": "resource_classes.aws.network",
        }
    },
    {
        "aws_acm": {
            "resource_name": "aws_acm_certificate.acm",
            "import_location": "resource_classes.aws.security",
        }
    },
    {
        "aws_ssm_parameter": {
            "resource_name": "aws_ssm_parameter.ssmparam",
            "import_location": "resource_classes.aws.management",
        }
    },
    # Before aws_dx, which would also match it: the Direct Connect gateway
    # is its own node, and its associations (to a Transit Gateway or virtual
    # private gateway) become its arrows
    {
        "aws_dx_gateway": {
            "resource_name": "aws_dx_gateway.directconnect",
            "import_location": "resource_classes.aws.network",
        }
    },
    {
        "aws_dx": {
            "resource_name": "aws_dx_connection.directconnect",
            "import_location": "resource_classes.aws.network",
        }
    },
    {
        "aws_lb": {
            "resource_name": "aws_lb.elb",
            "import_location": "resource_classes.aws.network",
        }
    },
    {
        "aws_ecs": {
            "resource_name": "aws_ecs_service.ecs",
            "import_location": "resource_classes.aws.compute",
        }
    },
    {
        "aws_internet_gateway": {
            "resource_name": "aws_internet_gateway.igw",
            "import_location": "resource_classes.aws.network",
        }
    },
    {
        "aws_efs_file_system": {
            "resource_name": "aws_efs_file_system.efs",
            "import_location": "resource_classes.aws.storage",
        }
    },
    {
        "aws_kms": {
            "resource_name": "aws_kms_key.kms",
            "import_location": "resource_classes.aws.kms",
        }
    },
    {
        "aws_eip": {
            "resource_name": "aws_eip.elastic_ip",
            "import_location": "resource_classes.eip.eip",
        }
    },
    {
        "aws_autoscaling_policy": {
            "resource_name": "aws_autoscaling_policy.autoscaling_policy",
            "import_location": "resource_classes.aws.compute",
        }
    },
    {
        "aws_sagemaker_endpoint": {
            "resource_name": "aws_sagemaker_endpoint.endpoint",
            "import_location": "resource_classes.aws.ml",
        }
    },
    {
        "aws_appsync_graphql_api": {
            "resource_name": "aws_appsync_graphql_api.graphql_api",
            "import_location": "resource_classes.aws.network",
        }
    },
    {
        "aws_secretsmanager_secret": {
            "resource_name": "aws_secretsmanager_secret.secretsmanager",
            "import_location": "resource_classes.aws.security",
        }
    },
    {
        "aws_cognito": {
            "resource_name": "aws_cognito_user_pool.cognito",
            "import_location": "resource_classes.aws.security",
        }
    },
    {
        "aws_wafv2": {
            "resource_name": "aws_wafv2_web_acl.waf",
            "import_location": "resource_classes.aws.security",
        }
    },
    {
        "aws_waf": {
            "resource_name": "aws_waf_web_acl.waf",
            "import_location": "resource_classes.aws.security",
        }
    },
]

# List of Group type nodes and order to draw them in
AWS_GROUP_NODES = [
    "aws_vpc",
    "aws_az",  # older name for tv_aws_az, kept so existing graphs still draw
    "tv_aws_az",
    "aws_group",
    "aws_account",
    "aws_appautoscaling_target",
    "aws_autoscaling_group",
    "aws_subnet",
    "aws_security_group",
    "tv_aws_onprem",
    "tv_aws_region",
]

# Any resource type with at least this many icons outside a network box is
# drawn in a box of its own, joined to other boxes by one line, so the full
# diagram stays readable without leaving anything out (constitution QR-007)
AWS_REPEATED_TYPE_BOX_MINIMUM = 10

# This many or more arrows between a box's members and one other box or
# resource are drawn as one box-to-box line; boxes named here keep their
# arrows (drawing._plan_box_links)
AWS_BOX_LINK_MINIMUM = 3
AWS_BOX_LINK_SKIP = ["shared_services"]

# Generic box a terravision.yml annotation declares a logical group with
# (add: aws_group.<name>, connect: aws_group.<name>: [members]). Its members
# leave any automatic group, and the box is placed inside the innermost
# container that holds all of them (graphmaker.place_annotation_groups)
AWS_LOGICAL_GROUP_NODES = ["aws_group"]

# Nodes to remove in simplified mode for a high-level services-only view
AWS_SIMPLIFIED_REMOVE_NODES = [
    # Group/container nodes
    "aws_vpc",
    "aws_az",
    "tv_aws_az",
    "aws_subnet",
    "aws_security_group",
    "aws_account",
    "tv_aws_region",
    # Networking plumbing
    "aws_route_table",
    "aws_route_table_association",
    "aws_route",
    "aws_eip",
    "aws_db_subnet_group",
    "aws_default_network_acl",
    "aws_default_route_table",
    "aws_default_security_group",
    "aws_security_group_rule",
    "aws_network_interface",
    # IAM chains
    "aws_iam_role",
    "aws_iam_policy",
    "aws_iam_role_policy_attachment",
    "aws_iam_role_policy",
    "aws_iam_instance_profile",
    "aws_iam_group",
    "aws_iam_policy_attachment",
    "tv_aws_iam",
    # Parts drawn in the full diagram that the overview can do without: a
    # Lambda layer, AgentCore parts that configure a component (a runtime's
    # endpoint, a memory's strategy, gateway targets, rules and policies, a
    # browser profile, resource policies, the token vault's key setting) and
    # a vector bucket's policy. The full diagram never hides them
    # (constitution IV, QR-007).
    "aws_lambda_layer_version",
    "aws_bedrockagentcore_agent_runtime_endpoint",
    "aws_bedrockagentcore_memory_strategy",
    "aws_bedrockagentcore_gateway_target",
    "aws_bedrockagentcore_gateway_rule",
    "aws_bedrockagentcore_policy",
    "aws_bedrockagentcore_browser_profile",
    "aws_bedrockagentcore_resource_policy",
    "aws_bedrockagentcore_token_vault_cmk",
    "aws_s3vectors_vector_bucket_policy",
]

# Of the types above, those that list what they give access to. Two resources
# on one list are not connected to each other, so no arrow joins them when
# the list is removed.
AWS_SIMPLIFIED_GRANT_TYPES = [
    "aws_iam_policy",
    "aws_iam_role_policy",
]

# In simplified mode, each of these types is drawn as one icon with a count
# ("IAM roles ×20") in the given box: enough to show they exist without
# drawing each one (issue #314). Linked summaries are joined in list order,
# and link_users draws a line to each resource that uses one. Each entry: the types counted,
# the label, and the box. Shared services of one type are also collapsed
# into one counted icon (see graphmaker.simplify_graphdict).
AWS_SIMPLIFIED_SUMMARY = [
    {
        "types": ["aws_iam_role"],
        "label": "IAM roles",
        "box": "aws_group.iam",
        # A line to each resource that uses a role
        "link_users": True,
    },
    {
        "types": [
            "aws_iam_policy",
            "aws_iam_role_policy",
            "aws_iam_role_policy_attachment",
            "aws_iam_policy_attachment",
        ],
        "label": "IAM policies",
        "box": "aws_group.iam",
    },
]

# Gateway types that surviving siblings should connect to when their shared
# parent group (VPC/subnet) is removed in simplified mode.
# e.g. Fargate in a private subnet routes through a NAT Gateway in the public
# subnet of the same VPC - removing subnets loses this implied relationship.
AWS_SIMPLIFIED_GATEWAY_TYPES = [
    "aws_nat_gateway",
]

# In simplified mode, compute in a network with one of these and no NAT
# gateway is linked to it: the network's box, which showed the path to the
# internet, is not drawn
AWS_SIMPLIFIED_INTERNET_GATEWAY_TYPES = ["aws_internet_gateway"]

# Compute resource types that should get connected to gateway types above
AWS_SIMPLIFIED_COMPUTE_TYPES = [
    "aws_instance",
    "aws_fargate",
    "aws_ecs_service",
    "aws_lambda_function",
    "aws_eks_cluster",
]

# Nodes to be drawn first inside the AWS Cloud but outside any subnets or VPCs
AWS_EDGE_NODES = [
    "aws_route53",
    "aws_cloudfront_distribution",
    "aws_internet_gateway",
    "aws_api_gateway",
    "aws_apigateway",
    "aws_cloudwatch_event",
    "aws_sns_topic",
    "aws_cognito",
    "aws_wafv2",
    "aws_waf",
    "aws_appsync",
]

# Nodes outside Cloud boundary
AWS_OUTER_NODES = [
    "tv_aws_users",
    "tv_aws_internet",
    "tv_aws_device",
    "tv_aws_onprem",
    "tv_aws_mobile_client",
    "tv_aws_server",
    "tv_aws_database",
    "tv_aws_client",
    "tv_aws_iot_sensor",
    # General icons for people and places outside AWS
    "tv_aws_user",
    "tv_aws_authenticated_user",
    "tv_aws_office_building",
    "tv_aws_management_console",
    "tv_aws_globe",
    "tv_aws_email",
]

# Order to draw nodes - leave empty string list till last to denote everything else
AWS_DRAW_ORDER = [
    AWS_OUTER_NODES,
    AWS_EDGE_NODES,
    AWS_GROUP_NODES,
    AWS_CONSOLIDATED_NODES,
    [""],
]

# List of prefixes where additional nodes should be created automatically
AWS_AUTO_ANNOTATIONS = [
    {"aws_route53": {"link": ["tv_aws_users.users"], "arrow": "reverse"}},
    {
        "aws_cloudfront_distribution": {
            "link": ["tv_aws_users.users"],
            "arrow": "reverse",
        }
    },
    # The connection starts at the customer's router: the graph's customer
    # gateway if it has one, otherwise a new one. The aws_customer_gateway
    # handler draws it in the corporate data centre box.
    {
        "aws_dx_connection": {
            "link": ["aws_customer_gateway.*"],
            "arrow": "reverse",
        }
    },
    {
        "aws_internet_gateway": {
            "link": ["tv_aws_internet.internet"],
            "delete": ["aws_nat_gateway."],
            "arrow": "forward",
        }
    },
    {"aws_eks_cluster": {"link": ["aws_eks_service.eks"], "arrow": "reverse"}},
    {"aws_nat_gateway": {"link": ["aws_internet_gateway.*"], "arrow": "forward"}},
    {"aws_ecs_service": {"link": ["aws_ecr_repository.ecr"], "arrow": "forward"}},
    {"aws_eks_cluster": {"link": ["aws_ecr_repository.ecr"], "arrow": "forward"}},
    {"aws_api_gateway": {"link": ["tv_aws_mobile_client.mobile"], "arrow": "reverse"}},
    {"aws_ecs_": {"link": ["aws_ecs_cluster.ecs"], "arrow": "forward"}},
    {
        "aws_lambda": {
            "link": ["aws_cloudwatch_log_group.cloudwatch"],
            "arrow": "forward",
        }
    },
    # AWS gives every AgentCore runtime and gateway a workload identity in
    # AgentCore Identity, which also checks callers' tokens for a JWT
    # authorizer: drawn as the plan's aws_bedrockagentcore_workload_identity
    # when it has one, otherwise as an implied one. The
    # aws_bedrockagentcore_workload_identity handler links it to the user
    # pool a JWT authorizer names. follow_forced_origin: the runtime, the
    # gateway and the identity keep their FORCED_ORIGIN arrow rules, which
    # other auto-annotated types are exempt from.
    {
        "aws_bedrockagentcore_agent_runtime.": {
            "link": ["aws_bedrockagentcore_workload_identity.*"],
            "arrow": "reverse",
            "follow_forced_origin": True,
        }
    },
    {
        "aws_bedrockagentcore_gateway.": {
            "link": ["aws_bedrockagentcore_workload_identity.*"],
            "arrow": "reverse",
            "follow_forced_origin": True,
        }
    },
    # The token vault's key setting belongs to AgentCore Identity and names
    # a KMS key: linked to both, so it is not a loose key-shaped icon
    {
        "aws_bedrockagentcore_token_vault_cmk.": {
            "link": ["aws_bedrockagentcore_workload_identity.*"],
            "arrow": "reverse",
            "follow_forced_origin": True,
        }
    },
    {
        "aws_bedrockagentcore_token_vault_cmk.": {
            "link": ["aws_kms_key.*"],
            "arrow": "forward",
            "follow_forced_origin": True,
        }
    },
    # Entry points the infrastructure implies, drawn as the people outside
    # AWS that use them, straight to the entry point as for CloudFront and
    # Route 53 (the Internet icon stands for the internet gateway
    # connection): users sign in to a Cognito user pool and call a Lambda
    # function URL, and IAM Roles Anywhere trusts certificates held by
    # workstations or servers outside AWS
    {
        "aws_cognito_user_pool.": {
            "link": ["tv_aws_users.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
        }
    },
    {
        "aws_lambda_function_url.": {
            "link": ["tv_aws_users.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
        }
    },
    {
        "aws_rolesanywhere_trust_anchor.": {
            "link": ["tv_aws_client.workstation"],
            "arrow": "reverse",
            "follow_forced_origin": True,
        }
    },
]

# Variant icons for the same service - matches keyword in meta data and changes resource type
AWS_NODE_VARIANTS = {
    "aws_ecs_service": {"FARGATE": "aws_fargate", "EC2": "aws_ec2ecs"},
    "aws_eks_cluster": {"compute_config": "aws_eks_cluster_auto"},
    # The kind of load balancer is its load_balancer_type, read exactly: a
    # keyword search found "network" in subnet names and drew ALBs as NLBs
    "aws_lb": {
        "attribute": "load_balancer_type",
        "default": "application",
        "values": {
            "application": "aws_alb",
            "network": "aws_nlb",
            "gateway": "aws_gwlb",
        },
    },
    "aws_rds": {
        "aurora-mysql": "aws_rds_aurora_mysql",
        "aurora-postgresql": "aws_rds_aurora_postgres",
        "aurora": "aws_rds_aurora",
        "mysql": "aws_rds_mysql",
        "postgres": "aws_rds_postgres",
        "mariadb": "aws_rds_mariadb",
        "oracle": "aws_rds_oracle",
        "sqlserver": "aws_rds_sqlserver",
    },
    "aws_db_instance": {
        "aurora-mysql": "aws_rds_aurora_mysql",
        "aurora-postgresql": "aws_rds_aurora_postgres",
        "aurora": "aws_rds_aurora",
        "mysql": "aws_rds_mysql",
        "postgres": "aws_rds_postgres",
        "mariadb": "aws_rds_mariadb",
        "oracle": "aws_rds_oracle",
        "sqlserver": "aws_rds_sqlserver",
    },
}

# Automatically reverse arrow direction for these resources when discovered through source
AWS_REVERSE_ARROW_LIST = [
    "aws_route53",
    "aws_cloudfront",
    "aws_cloudwatch_event",  # EventBridge emits events TO Lambda (reverse direction)
    "aws_sfn_state_machine",  # Step Functions orchestrates services (reverse direction)
    "aws_vpc.",
    "aws_subnet.",
    "aws_appautoscaling_target",
    "aws_iam_role.",
    "aws_rds_aurora",
]

# Force certain resources to be a destination connection only - original TF node relationships only
AWS_FORCED_DEST = ["aws_rds", "aws_instance", "aws_elasticache"]

# Force certain resources to be a origin connection only - original TF node relationships only
AWS_FORCED_ORIGIN = [
    "aws_route53",
    "aws_cloudfront_distribution",
    "aws_cloudwatch_event",  # EventBridge emits events (source only, not destination)
    "aws_sns_topic",  # SNS emits messages to subscribers (source only, not destination)
    "aws_sfn_state_machine",  # Step Functions orchestrates services (source only, not destination)
    "aws_s3_bucket_notification",  # S3 notifications trigger services (source only, not destination)
    "aws_wafv2_web_acl",  # WAF protects resources (source only, not destination)
    "aws_waf_web_acl",  # WAF Classic protects resources (source only, not destination)
    # AgentCore: Terraform references run from what is used to its user (the
    # runtime names its memory, gateway, tools and tables), so the arrows
    # point at the runtime. The runtime calls them. Listed after the gateway:
    # when both are origins, the later one is reversed to point away.
    # A gateway target before its gateway: gateway -> target keeps its
    # direction and the function's link turns into target -> function
    "aws_bedrockagentcore_gateway_target.",
    "aws_bedrockagentcore_gateway.",
    "aws_bedrockagentcore_agent_runtime.",
    # After the gateway and runtime, so its arrows to them keep their
    # direction (between two origins the arrow is turned only towards the
    # earlier entry), while a user pool's arrow to it is turned round
    "aws_bedrockagentcore_workload_identity.",
]


AWS_IMPLIED_CONNECTIONS = {
    "certificate_arn": "aws_acm_certificate",
    "container_definitions": "aws_ecr_repository",
}

# Generate AWS_SPECIAL_RESOURCES from RESOURCE_HANDLER_CONFIGS for backward compatibility with older functions
# Include any resource pattern that has transformations or additional handlers
AWS_SPECIAL_RESOURCES = {
    pattern: config.get("additional_handler_function", f"config_handler_{pattern}")
    for pattern, config in RESOURCE_HANDLER_CONFIGS.items()
}

AWS_SHARED_SERVICES = [
    "aws_acm_certificate",
    "aws_cloudwatch_log_group",
    "aws_ecr_repository",
    "aws_efs_file_system",
    "aws_ssm_parameter",
    "aws_kms_key",
    "aws_eip",
    "aws_secretsmanager",
]

# Boxes that hold most of a diagram, so say nothing about one icon in them. An
# icon in no other box still gets its arrows to and from shared services, which
# are otherwise left out: without them it would float with no arrow at all.
AWS_OUTERMOST_BOXES = ["tv_aws_region", "aws_account"]

AWS_ALWAYS_DRAW_LINE = [
    "aws_lb",
    "aws_iam_role",
    "aws_volume_attachment",
    "aws_alb",
    "aws_nlb",
    "aws_gwlb",
    "aws_efs_access_point",
    "aws_efs_mount_target",
    "aws_ecs_service",
    "aws_rds_aurora",
    "aws_rds_mysql",
    "aws_rds_postgres",
]
# Resources that should never have lines drawn between them
AWS_NEVER_DRAW_LINE = []

# Resources that should be disconnected
AWS_DISCONNECT_LIST = []

# Resources that should be hidden from the diagram by default
AWS_HIDE_NODES = [
    "aws_security_group_rule",
    # Plumbing with no architectural meaning, and no icon in the AWS set - all
    # of these were drawing as unlabelled generic boxes and emitting a
    # "no icon" warning on every run.
    # aws_route_table_association is the node that gets drawn, carrying the
    # route table icon, because in Terraform it is the association that holds
    # the link to the subnet. The table and its individual routes would draw
    # the same icon again with nothing added.
    "aws_route",
    "aws_route_table",
    # The same for a Transit Gateway: its route tables, routes and their
    # associations decide where traffic goes between attachments, which the
    # attachments' arrows already show.
    "aws_ec2_transit_gateway_route",
    "aws_ec2_transit_gateway_route_table",
    "aws_ec2_transit_gateway_route_table_association",
    "aws_ec2_transit_gateway_route_table_propagation",
    # Network Firewall's rules: the firewall endpoints are what sits in the
    # network, and the policy and its rule groups configure them.
    "aws_networkfirewall_firewall_policy",
    "aws_networkfirewall_rule_group",
    "aws_vpc_dhcp_options",
    "aws_vpc_dhcp_options_association",
    # Wraps an IAM role for attachment to an instance; the role is what
    # matters and is drawn already.
    "aws_iam_instance_profile",
    # AWS creates these with every VPC whether or not you use them, so they
    # are noise on a diagram of what was actually designed.
    "aws_default_route_table",
    "aws_default_network_acl",
    "aws_default_security_group",
    # Settings applied TO a bucket rather than things in their own right - they
    # would each draw a second bucket icon beside the bucket they configure.
    "aws_s3_bucket_lifecycle_configuration",
    "aws_s3_bucket_logging",
    "aws_s3_bucket_policy",
    "aws_s3_bucket_server_side_encryption_configuration",
    "aws_s3_bucket_versioning",
    # Rules inside a security group, like aws_security_group_rule above
    "aws_vpc_security_group_egress_rule",
    "aws_vpc_security_group_ingress_rule",
    # Policies attached to a resource, not architecture
    "aws_appautoscaling_policy",
    "aws_ecr_lifecycle_policy",
    # A generated value, not infrastructure
    "random_password",
    # More settings applied to a bucket (see above). The notification and
    # replication handlers draw the bucket-to-target and source-to-destination
    # arrows directly, so hiding these nodes loses no connection.
    "aws_s3_bucket_public_access_block",
    "aws_s3_bucket_website_configuration",
    "aws_s3_bucket_acl",
    "aws_s3_bucket_notification",
    "aws_s3_bucket_replication_configuration",
    # Permission for a service to invoke a function: a grant, not a resource.
    # API Gateway handling links the API to the function through it before
    # drawing, so the link survives the node being hidden.
    "aws_lambda_permission",
    # Policies attached to a queue or a user group, not architecture
    "aws_sqs_queue_policy",
    "aws_iam_group_policy_attachment",
    # Which subnets a database or cache may use: the database and cache are
    # drawn in those subnets already.
    "aws_db_subnet_group",
    "aws_elasticache_subnet_group",
    # Account-wide IAM settings and a user's credentials, not architecture
    "aws_iam_account_password_policy",
    "aws_iam_account_alias",
    "aws_iam_access_key",
    "aws_iam_user_login_profile",
]

# Resources that should skip automatic expansion in handle_singular_references
# These resources are manually matched to subnets by suffix in their handlers
AWS_SKIP_SINGULAR_EXPANSION = [
    "aws_eks_fargate_profile",
    "aws_eks_node_group",
]

AWS_ACRONYMS_LIST = [
    "acm",
    "acm",
    "alb",
    "api",
    "cdn",
    "db",
    "dx",
    "ebs",
    "ec2",
    "ecr",
    "ecs",
    "efs",
    "eip",
    "eks",
    "elb",
    "etl",
    "igw",
    "iam",
    "ip",
    "kms",
    "lb",
    "nat",
    "nlb",
    "rds",
    "s3",
    "sns",
    "sqs",
    "vpc",
    "vpn",
    "waf",
    "dms",
    "tgw",
    "crm",
    "dns",
    "erp",
    "mgn",
    "ml",
    "acl",
    "cdc",
    "dlq",
    "mwaa",
    "sftp",
    "emr",
]

AWS_NAME_REPLACEMENTS = {
    "az": "Availability Zone",
    "alb": "App Load Balancer",
    "appautoscaling_target": "Auto Scaling",
    "route_table_association": "Route Table",
    "ecs_service_fargate": "Fargate",
    "eip": "Elastic IP",
    "instance": "EC2",
    "lambda_function": "Lambda",
    "iam_role": "Role",
    "dx": "Direct Connect",
    "cloudfront_distribution": "Cloudfront",
    "iam_policy": "policy",
    "lb": "ELB Service",
    "gwlb": "Gateway Load Balancer",
    # API namespaces that read as one word: bedrockagentcore_gateway
    "bedrockagentcore": "AgentCore",
    "bedrockagentcore_agent_runtime": "AgentCore Runtime",
    "bedrockagentcore_workload_identity": "AgentCore Identity",
    "bedrockagentcore_token_vault_cmk": "AgentCore Token Vault Key",
    "bedrockagent": "Bedrock Agent",
    "bedrockagent_knowledge_base": "Knowledge Base",
    "s3tables": "S3 Tables",
    "s3tables_table_bucket": "S3 Table Bucket",
    "s3vectors": "S3 Vectors",
    "s3vectors_vector_bucket": "S3 Vector Bucket",
    # Service names Terraform writes as one word
    "apigatewayv2": "API Gateway",
    "codeartifact": "CodeArtifact",
    "codecommit": "CodeCommit",
    "codeconnections": "CodeConnections",
    "emrserverless": "EMR Serverless",
    "globalaccelerator": "Global Accelerator",
    "lakeformation": "Lake Formation",
    "networkfirewall": "Network Firewall",
    "opensearchserverless": "OpenSearch Serverless",
    "redshiftserverless": "Redshift Serverless",
    "secretsmanager": "Secrets Manager",
    "securityhub": "Security Hub",
    "wafv2": "WAF",
    # Whole types whose name in full leaves no room for the resource's own name
    "chatbot_slack_channel_configuration": "Chatbot Slack Channel",
    "cloudwatch_event_bus": "EventBridge Bus",
    "cloudwatch_event_rule": "EventBridge Rule",
    "codeconnections_connection": "CodeConnections",
    "config_configuration_recorder": "Config Recorder",
    "dms_replication_instance": "DMS Instance",
    "dx_connection": "Direct Connect",
    "ec2_client_vpn_endpoint": "Client VPN",
    "ec2_transit_gateway_vpc_attachment": "Transit Gateway Attachment",
    "elasticache_replication_group": "ElastiCache",
    "elasticache_serverless_cache": "ElastiCache",
    "globalaccelerator_accelerator": "Global Accelerator",
    "glue_catalog_database": "Glue Database",
    "kinesis_firehose_delivery_stream": "Data Firehose",
    "networkfirewall_firewall": "Network Firewall",
    "prometheus_workspace": "Prometheus",
    "rds_aurora_postgres": "Aurora Postgres",
    "route53_resolver_endpoint": "Route53 Resolver",
    "secretsmanager_secret": "Secrets Manager",
    "sns_topic_subscription": "SNS Subscription",
    "vpc_peering_connection": "VPC Peering",
    "this": "",
    "bedrockagentcore_api_key_credential_provider": "AgentCore API Key",
    "bedrockagentcore_code_interpreter": "Code Interpreter",
    "bedrockagentcore_oauth2_credential_provider": "AgentCore OAuth",
    "bedrockagentcore_online_evaluation_config": "Online Evaluation",
    "sagemaker_model_package_group": "Model Registry",
    "sagemaker_feature_group": "Feature Store",
}

# Configuration patterns for multi-instance resource detection
# Each pattern defines:
# - resource_types: List of Terraform resource types to check
# - trigger_attributes: Attributes that trigger expansion (e.g., "subnets", "zones")
# - also_expand_attributes: Attributes containing related resources to also expand
# - resource_pattern: Regex pattern to extract resource references from attribute values
# - link_referenced_instances: Draw each copy in the network the attribute
#   names (graphmaker._link_subnets_to_spanning_resources)
AWS_MULTI_INSTANCE_PATTERNS = [
    {
        "resource_types": ["aws_lb", "aws_alb", "aws_nlb", "aws_gwlb"],
        "trigger_attributes": ["subnets"],
        "also_expand_attributes": ["security_groups"],
        "resource_pattern": r"\$\{(aws_\w+\.\w+)",
        "description": "ALB/NLB spanning multiple subnets",
    },
    {
        "resource_types": ["aws_lb", "aws_alb", "aws_nlb", "aws_gwlb"],
        "trigger_attributes": ["subnet_mapping", "dynamic"],
        "also_expand_attributes": ["security_groups"],
        # Not the Elastic IP named beside each subnet
        "resource_pattern": r"\$\{(aws_subnet\.\w+)",
        "description": "NLB with its subnets in subnet_mapping blocks",
    },
    {
        "resource_types": ["aws_ecs_service"],
        "trigger_attributes": ["subnets"],
        "also_expand_attributes": ["security_groups"],
        "resource_pattern": r"\$\{(aws_\w+\.\w+)",
        "description": "ECS service spanning multiple subnets",
    },
    # Network-attached resources with one network interface per subnet.
    # Only subnet references count: vpc_id and the like sit beside them.
    {
        "resource_types": ["aws_ec2_transit_gateway_vpc_attachment"],
        "trigger_attributes": ["subnet_ids"],
        "also_expand_attributes": [],
        "resource_pattern": r"\$\{(aws_subnet\.\w+)",
        "link_referenced_instances": True,
        "description": "Transit Gateway attachment with a subnet in each zone",
    },
    {
        "resource_types": ["aws_networkfirewall_firewall"],
        "trigger_attributes": ["subnet_mapping", "dynamic"],
        "also_expand_attributes": [],
        "resource_pattern": r"\$\{(aws_subnet\.\w+)",
        "link_referenced_instances": True,
        "description": "Network Firewall with an endpoint in each subnet",
    },
    {
        "resource_types": ["aws_vpc_endpoint"],
        "trigger_attributes": ["subnet_ids"],
        "also_expand_attributes": [],
        "resource_pattern": r"\$\{(aws_subnet\.\w+)",
        "link_referenced_instances": True,
        "description": "Interface VPC endpoint with a network interface in each subnet",
    },
    {
        "resource_types": ["aws_directory_service_directory"],
        "trigger_attributes": ["vpc_settings", "connect_settings"],
        "also_expand_attributes": [],
        "resource_pattern": r"\$\{(aws_subnet\.\w+)",
        "link_referenced_instances": True,
        "description": "Directory Service with domain controllers in two subnets",
    },
    {
        "resource_types": [
            "aws_bedrockagentcore_agent_runtime",
            "aws_bedrockagentcore_code_interpreter",
            "aws_bedrockagentcore_browser",
        ],
        "trigger_attributes": ["network_configuration"],
        "also_expand_attributes": [],
        "resource_pattern": r"\$\{(aws_subnet\.\w+)",
        "link_referenced_instances": True,
        "description": "AgentCore runtime, code interpreter or browser in VPC mode, with a network interface in each subnet",
    },
    # Add more AWS patterns as needed
]

# Replace with your OLLAMA server IP and port number
OLLAMA_HOST = "http://localhost:11434"

# Default Ollama model used by --ai-annotate ollama. Must be already
# pulled to the local Ollama server (`ollama pull <model>`). Any model
# the server has installed is valid — llama3, mistral, qwen2.5,
# llama3.1, etc.
OLLAMA_MODEL = "llama3"

# Resources linking two group boxes together - drawn as an edge between the
# boxes rather than an icon inside one of them (see _draw_group_links)
AWS_GROUP_LINKS = [
    {
        "resource_type": "aws_vpc_peering_connection",
        "local_attribute": "vpc_id",
        "icon": "resource_images/aws/networking-content-delivery/vpc-peering-connection.png",
        "remote_attribute": "peer_vpc_id",
        "label": "peering",
    },
]

# Nodes whose links always carry traffic both ways, so they are drawn with a
# two-way arrow regardless of which direction Terraform happened to express.
# The internet is a medium rather than a destination - a resource reaching out
# and a user coming in are the same line - and a site-to-site VPN tunnel is
# bidirectional by definition.
AWS_BIDIRECTIONAL_NODES = ["tv_aws_internet", "tv_aws_onprem"]


# What a type is, for the shared graph code (graphmaker._types_on_any_cloud)

# Data sources that only look a value up and are never drawn
AWS_LOOKUP_DATA_SOURCE_TYPES = [
    "aws_availability_zones",
    "aws_region",
    "aws_caller_identity",
    "aws_partition",
    "aws_ami",
    "aws_arn",
    "aws_ip_ranges",
    "aws_prefix_list",
    "aws_canonical_user_id",
    "aws_billing_service_account",
    "aws_elb_service_account",
    "aws_iam_policy_document",
    "aws_iam_policy",
    "aws_kms_key",
    "aws_kms_alias",
    "aws_ssm_parameter",
    "aws_secretsmanager_secret",
    "aws_secretsmanager_secret_version",
]

# Data sources whose id is only a scope or container, so a reference to one is
# not drawn as an arrow
AWS_UNLINKED_DATA_SOURCE_TYPES = ["aws_vpc"]

# Networks and subnets that data sources may bring in from another stack
AWS_NETWORK_TYPES = ["aws_vpc."]
AWS_SUBNET_TYPES = ["aws_subnet."]

# Firewalls drawn as a box around what they protect, never as the start of an
# arrow; FIREWALL_GROUP_TYPES includes their rules
AWS_FIREWALL_BOX_TYPES = ["aws_security_group."]
AWS_FIREWALL_GROUP_TYPES = ["aws_security_group"]

# Drawn once however many subnets use it
AWS_NEVER_NUMBERED_TYPES = ["aws_route_table."]

# Boxes a numbered resource may link to from any subnet
AWS_ZONE_AND_GROUP_TYPES = ["aws_group.", "aws_az."]
AWS_SHARED_GROUP_NAMES = ["aws_group.shared"]
