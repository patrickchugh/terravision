"""AWS-specific resource handler configurations.

Defines transformation pipelines for AWS resources in a config-driven manner.
Patterns support wildcards via substring matching.
"""

RESOURCE_HANDLER_CONFIGS = {
    "aws_eks_node_group": {
        "description": "Pure Config-Driven: Expand EKS node groups to numbered instances per subnet",
        "transformations": [
            {
                "operation": "expand_to_numbered_instances",
                "params": {
                    "resource_pattern": "aws_eks_node_group",
                    "subnet_key": "subnet_ids",
                    "skip_if_numbered": True,
                    # Workers run in the private subnets unless told otherwise
                    "default_parent_name": "private",
                },
            },
        ],
    },
    "aws_eks_fargate_profile": {
        "description": "Pure Config-Driven: Expand Fargate profiles to numbered instances per subnet",
        "transformations": [
            {
                "operation": "expand_to_numbered_instances",
                "params": {
                    "resource_pattern": "aws_eks_fargate_profile",
                    "subnet_key": "subnet_ids",
                    "skip_if_numbered": True,
                    # Workers run in the private subnets unless told otherwise
                    "default_parent_name": "private",
                },
            },
        ],
    },
    "aws_iam_instance_profile": {
        "description": "Pure Config-Driven: Bridge IAM role connections through instance profiles to target resources (launch templates, EC2, etc.)",
        "transformations": [
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "aws_iam_role",
                    "intermediate_pattern": "aws_iam_instance_profile",
                    "target_pattern": "aws_",
                    "remove_intermediate": False,
                },
            },
        ],
    },
    "aws_iam_role_policy_attachment": {
        "description": "Pure Config-Driven: Bridge IAM role connections through policy attachments to target policy",
        "transformations": [
            {
                "operation": "link_via_common_connection",
                "params": {
                    "source_pattern": "aws_iam_role.",
                    "target_pattern": "aws_iam_policy",
                    "remove_shared_connection": False,
                },
            },
            {
                "operation": "delete_nodes",
                "params": {
                    "resource_pattern": "aws_iam_role_policy_attachment",
                    "remove_from_parents": True,
                },
            },
        ],
    },
    "aws_autoscaling_group": {
        "description": "Pure Config-Driven: Expand autoscaling groups to numbered instances per subnet, each with its own launch template and scaling policies",
        "transformations": [
            {
                "operation": "expand_to_numbered_instances",
                "params": {
                    "resource_pattern": "aws_autoscaling_group",
                    "subnet_key": "vpc_zone_identifier",
                    # A group is drawn as a box: its other links would pull
                    # what they point at (an EKS cluster) inside it
                    "inherit_connections": False,
                    "numbered_children": [
                        "aws_launch_template",
                        "aws_autoscaling_policy",
                    ],
                },
            },
        ],
    },
    "random_string": {
        "description": "Pure Config-Driven: Remove random string resources",
        "transformations": [
            {
                "operation": "delete_nodes",
                "params": {
                    "resource_pattern": "random_string.",
                    "remove_from_parents": True,
                },
            },
        ],
    },
    "aws_customer_gateway": {
        "description": "Pure Config-Driven: Draw customer gateways, the AWS record of a router on the customer's premises, inside a corporate data centre box outside the AWS Cloud",
        "transformations": [
            {
                "operation": "move_into_group",
                "params": {
                    "resource_pattern": "aws_customer_gateway",
                    "group_name": "tv_aws_onprem.corporate_datacenter",
                },
            },
        ],
    },
    "aws_db_subnet_group": {
        "description": "Pure Config-Driven: Move DB subnet groups from subnets to VPC, redirect to security groups",
        "transformations": [
            {
                "operation": "move_to_vpc_parent",
                "params": {
                    "resource_pattern": "aws_db_subnet_group",
                },
            },
            {
                "operation": "redirect_to_security_group",
                "params": {
                    "resource_pattern": "aws_db_subnet_group",
                },
            },
        ],
    },
    "aws_cloudfront_distribution": {
        "description": "Pure Config-Driven: Connect CloudFront to the load balancers and other origins it serves",
        "transformations": [
            {
                "operation": "link_via_shared_child",
                "params": {
                    "source_pattern": "aws_cloudfront",
                    "target_pattern": "aws_lb",
                    "remove_intermediate": False,
                },
            },
            {
                "operation": "link_by_metadata_pattern",
                "params": {
                    "source_pattern": "aws_cloudfront",
                    "target_resource": "aws_acm_certificate.acm",
                    "metadata_key": "viewer_certificate",
                    "metadata_value_pattern": "acm_certificate_arn",
                },
            },
        ],
    },
    "aws_api_gateway_rest_api": {
        "description": "Pure Config-Driven: Link consolidated API Gateway to Lambda via shared lambda_permission connection",
        "transformations": [
            {
                "operation": "link_via_common_connection",
                "params": {
                    "source_pattern": "aws_api_gateway_integration",
                    "target_pattern": "aws_lambda_function",
                    "remove_shared_connection": False,
                },
            },
        ],
    },
    "aws_route_table": {
        "description": "Pure Config-Driven: Give each subnet its own copy of a route table shared with its siblings - a node can only be drawn in one cluster, so sharing leaves the other subnets empty and they drift out of their parent",
        "transformations": [
            {
                "operation": "expand_shared_children",
                "params": {
                    "parent_pattern": "aws_subnet.",
                    "child_pattern": "aws_route_table.",
                },
            },
        ],
    },
    "aws_subnet": {
        "description": "Pure Config-Driven: Give each subnet its own copy of a shared NAT gateway, then create availability zone nodes and link to subnets, reading each subnet's zone from the plan",
        "transformations": [
            # A NAT gateway shared by several subnets gets a copy in each,
            # since a node is drawn in one box only; every other link to it
            # (its Elastic IP, routes) moves to the copies too. Under
            # aws_subnet, not an aws_nat_gateway key: an exact-type key would
            # also stop count-numbering for NAT gateways (SPECIAL_RESOURCES).
            {
                "operation": "expand_shared_children",
                "params": {
                    "parent_pattern": "aws_subnet.",
                    "child_pattern": "aws_nat_gateway.",
                },
            },
            # Insert AZ nodes between VPC and subnet (VPC→subnet becomes VPC→AZ→subnet)
            # This transformer handles both unlinking and relinking in one operation
            {
                "operation": "insert_intermediate_node",
                "params": {
                    "parent_pattern": "aws_vpc",
                    "child_pattern": "aws_subnet",
                    "intermediate_node_generator": "generate_az_node_name",
                    "plan_metadata_keys": [
                        "availability_zone",
                        "availability_zone_id",
                        "region",
                    ],
                    "create_if_missing": True,
                    # Two VPCs in the same zone each get their own zone box
                    "one_per_parent": True,
                },
            },
        ],
    },
    "aws_lambda_function": {
        "description": "Pure Config-Driven: Move Lambda functions from subnets to VPC level to avoid duplication",
        "transformations": [
            {
                "operation": "move_to_vpc_parent",
                "params": {
                    "resource_pattern": "aws_lambda_function",
                },
            },
        ],
    },
    "aws_appautoscaling_target": {
        "description": "Hybrid: Number an autoscaling target and its service per subnet, and draw the target in the subnet in place of the service",
        # The function copies the subnet's count first; then the transformer
        # turns subnet -> service into subnet -> target
        "handler_execution_order": "before",
        "additional_handler_function": "aws_handle_autoscaling",
        "transformations": [
            {
                "operation": "link_via_common_connection",
                "params": {
                    "source_pattern": "aws_subnet",
                    "target_pattern": "aws_appautoscaling_target",
                    "remove_shared_connection": True,
                },
            },
        ],
    },
    "aws_efs_file_system": {
        "description": "Hybrid: Handle EFS mount targets and file system relationships",
        "transformations": [
            {
                "operation": "bidirectional_link",
                "params": {
                    "source_pattern": "aws_efs_mount_target",
                    "target_pattern": "aws_efs_file_system",
                    "cleanup_reverse": True,
                },
            },
        ],
        "additional_handler_function": "aws_handle_efs",
    },
    "aws_security_group": {
        "description": "Pure Function: Process security group relationships and reverse connections",
        "additional_handler_function": "aws_handle_sg",
    },
    "aws_lb": {
        "description": "Pure Function: Handle load balancer type variants and connections",
        "additional_handler_function": "aws_handle_lb",
    },
    "aws_eks": {
        "description": "Pure Function: Handle EKS cluster and node group configurations",
        "additional_handler_function": "aws_handle_eks",
    },
    "helm_release": {
        "description": "Pure Function: Handle helm release resources",
        "additional_handler_function": "helm_release_handler",
    },
    "aws_elasticache_replication_group": {
        "description": "Pure Config-Driven: Expand replication groups to numbered instances per subnet",
        "transformations": [
            {
                "operation": "expand_to_numbered_instances",
                "params": {
                    "resource_pattern": "aws_elasticache_replication_group",
                    "subnet_key": "subnet_group_name",
                    "skip_if_numbered": True,
                    "inherit_connections": False,
                },
            },
            {
                "operation": "move_to_vpc_parent",
                "params": {
                    "resource_pattern": "aws_elasticache_subnet_group",
                },
            },
            {
                "operation": "redirect_to_security_group",
                "params": {
                    "resource_pattern": "aws_elasticache_subnet_group",
                },
            },
        ],
    },
    "aws_elasticache_cluster": {
        "description": "Pure Config-Driven: Expand ElastiCache clusters to numbered instances per subnet",
        "transformations": [
            {
                "operation": "expand_to_numbered_instances",
                "params": {
                    "resource_pattern": "aws_elasticache_cluster",
                    "subnet_key": "subnet_group_name",
                    "skip_if_numbered": True,
                    "inherit_connections": False,
                },
            },
        ],
    },
    "aws_sagemaker_endpoint": {
        "description": "Pure Config-Driven: Delete endpoint_configuration (consolidation via AWS_CONSOLIDATED_NODES)",
        "transformations": [
            {
                "operation": "delete_nodes",
                "params": {
                    "resource_pattern": "aws_sagemaker_endpoint_configuration",
                    "remove_from_parents": True,
                },
            },
        ],
    },
    "aws_vpc": {
        "description": "Pure Config-Driven: Draw each VPC in a box for its region when the VPCs span more than one region (single-region diagrams get no region box)",
        "transformations": [
            {
                "operation": "group_by_provider_region",
                "params": {
                    "resource_type": "aws_vpc",
                    "region_type": "tv_aws_region",
                },
            },
        ],
    },
    "aws_s3_bucket": {
        "description": "Hybrid: Draw S3 buckets in boxes for their regions when they span more than one, with an arrow for each replication between them",
        "transformations": [
            {
                "operation": "group_by_provider_region",
                "params": {
                    "resource_type": "aws_s3_bucket",
                    "region_type": "tv_aws_region",
                    "use_default_region": False,
                    "companion_types": ["aws_s3_bucket_versioning"],
                },
            },
        ],
        "additional_handler_function": "aws_link_s3_replication",
    },
    "aws_s3_bucket_notification": {
        "description": "Pure Config-Driven: Link S3 notifications to targets + create transitive S3 bucket → target links",
        "transformations": [
            {
                "operation": "link_by_metadata_pattern",
                "params": {
                    "source_pattern": "aws_s3_bucket_notification",
                    "target_resource": "aws_lambda_function",
                    "metadata_key": "lambda_function",
                    "metadata_value_pattern": "arn:aws:lambda",
                },
            },
            {
                "operation": "link_by_metadata_pattern",
                "params": {
                    "source_pattern": "aws_s3_bucket_notification",
                    "target_resource": "aws_sns_topic",
                    "metadata_key": "topic",
                    "metadata_value_pattern": "arn:aws:sns",
                },
            },
            {
                "operation": "link_by_metadata_pattern",
                "params": {
                    "source_pattern": "aws_s3_bucket_notification",
                    "target_resource": "aws_sqs_queue",
                    "metadata_key": "queue",
                    "metadata_value_pattern": "arn:aws:sqs",
                },
            },
            # Create transitive links: S3 bucket → Lambda (via notification intermediate)
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "aws_s3_bucket",
                    "intermediate_pattern": "aws_s3_bucket_notification",
                    "target_pattern": "aws_lambda_function",
                    "remove_intermediate": False,
                },
            },
            # Create transitive links: S3 bucket → SNS (via notification intermediate)
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "aws_s3_bucket",
                    "intermediate_pattern": "aws_s3_bucket_notification",
                    "target_pattern": "aws_sns_topic",
                    "remove_intermediate": False,
                },
            },
            # Create transitive links: S3 bucket → SQS (via notification intermediate)
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "aws_s3_bucket",
                    "intermediate_pattern": "aws_s3_bucket_notification",
                    "target_pattern": "aws_sqs_queue",
                    "remove_intermediate": False,
                },
            },
        ],
    },
    "aws_secretsmanager_secret": {
        "description": "Pure Config-Driven: Link Secrets Manager to rotation Lambda functions",
        "transformations": [
            {
                "operation": "link_by_metadata_pattern",
                "params": {
                    "source_pattern": "aws_secretsmanager_secret_rotation",
                    "target_resource": "aws_lambda_function",
                    "metadata_key": "rotation_lambda_arn",
                    "metadata_value_pattern": "function:",
                },
            },
        ],
    },
    "aws_glue_catalog_table": {
        "description": "Pure Config-Driven: Link Glue Catalog tables to the S3 buckets they read (tables reach their databases through the Terraform graph)",
        "transformations": [
            {
                "operation": "link_by_metadata_pattern",
                "params": {
                    "source_pattern": "aws_glue_catalog_table",
                    "target_resource": "aws_s3_bucket",
                    "metadata_key": "storage_descriptor",
                    "metadata_value_pattern": "s3://",
                },
            },
        ],
    },
    "aws_appsync_graphql_api": {
        "description": "Pure Config-Driven: Consolidate AppSync resources + delete resolver nodes (consolidation via AWS_CONSOLIDATED_NODES)",
        "transformations": [
            {
                "operation": "delete_nodes",
                "params": {
                    "resource_pattern": "aws_appsync_resolver",
                    "remove_from_parents": True,
                },
            },
        ],
    },
    "aws_bedrockagentcore_gateway_target": {
        "description": "Pure Function: Link a gateway target to the Lambda it calls when its ARN is written out literally (AWS_FORCED_ORIGIN sets the arrow directions)",
        "additional_handler_function": "aws_handle_agentcore_gateway_targets",
    },
    # Keyed on any AgentCore type: handlers run for types in the plan, and
    # the AgentCore Identity node is often implied (AWS_AUTO_ANNOTATIONS)
    "aws_bedrockagentcore_": {
        "description": "Hybrid: Link AgentCore Identity to the user pool a runtime's or gateway's JWT authorizer validates tokens against, and mark MCP and A2A parts",
        "additional_handler_function": "aws_handle_agentcore_labels",
        "transformations": [
            {
                # The authorizer makes the pool point at its runtime or
                # gateway, which AgentCore Identity also points at: that
                # arrow becomes pool -> Identity, and FORCED_ORIGIN turns
                # it into Identity -> pool. Runtimes using IAM share no
                # link with a pool, so get none.
                "operation": "link_via_common_connection",
                "params": {
                    "source_pattern": "aws_cognito_user_pool.",
                    "target_pattern": "aws_bedrockagentcore_workload_identity.",
                    "remove_shared_connection": True,
                },
            },
        ],
    },
    "aws_kinesis_firehose_delivery_stream": {
        "description": "Pure Config-Driven: Point a Firehose stream at where it delivers, the function that transforms its records and its error log; a subscription filter's log group points at the stream",
        "transformations": [
            {
                "operation": "point_along_references",
                "params": {
                    "resource_patterns": ["aws_kinesis_firehose_delivery_stream."],
                    # Not its role or the stream it reads, which point at it
                    "only_with": [
                        "aws_s3_bucket.",
                        "aws_lambda_function.",
                        "aws_cloudwatch_log_group.",
                        "aws_opensearch",
                        "aws_elasticsearch_domain",
                        "aws_redshift",
                    ],
                },
            },
        ],
    },
    "aws_lambda_event_source_mapping": {
        "description": "Pure Config-Driven: Draw each event source (SQS, Kinesis, DynamoDB Streams) straight to the Lambda function it triggers, without the mapping node",
        "transformations": [
            {
                "operation": "link_peers_via_intermediary",
                "params": {
                    "intermediary_pattern": "aws_lambda_event_source_mapping",
                    "source_pattern": "aws_sqs_queue",
                    "target_pattern": "aws_lambda_function",
                    "remove_intermediary": True,
                },
            },
            {
                "operation": "link_peers_via_intermediary",
                "params": {
                    "intermediary_pattern": "aws_lambda_event_source_mapping",
                    "source_pattern": "aws_kinesis_stream",
                    "target_pattern": "aws_lambda_function",
                    "remove_intermediary": True,
                },
            },
            {
                "operation": "link_peers_via_intermediary",
                "params": {
                    "intermediary_pattern": "aws_lambda_event_source_mapping",
                    "source_pattern": "aws_dynamodb_table",
                    "target_pattern": "aws_lambda_function",
                    "remove_intermediary": True,
                },
            },
        ],
    },
    "aws_": {
        "description": "Pure Config-Driven: Group shared services and auto-group duplicated resource types (runs last)",
        "transformations": [
            {
                "operation": "group_shared_services",
                "params": {
                    "service_patterns": [
                        "aws_acm_certificate",
                        "aws_cloudwatch_log_group",
                        "aws_ecr_repository",
                        "aws_efs_file_system",
                        "aws_ssm_parameter",
                        "aws_kms_key",
                        "aws_eip",
                        "aws_secretsmanager",
                    ],
                    "group_name": "aws_group.shared_services",
                    # Every AWS service uses IAM, whether or not the code
                    # has a resource for it
                    "always_include": "tv_aws_iam.iam",
                },
            },
            {
                # The agent's AgentCore parts in one box, so they read as one
                # system. Parts already in a network box (a VPC-mode code
                # interpreter in its subnet) stay there.
                "operation": "group_shared_services",
                "params": {
                    "service_patterns": ["aws_bedrockagentcore_", "tv_aws_agentcore_"],
                    "group_name": "aws_group.bedrock_agentcore",
                    "skip_contained": True,
                    "minimum": 2,
                },
            },
            {
                # IAM roles in a box of their own, from two: a box around a
                # single icon only adds clutter
                "operation": "group_shared_services",
                "params": {
                    "service_patterns": ["aws_iam_role."],
                    "group_name": "aws_group.iam_roles",
                    "minimum": 2,
                },
            },
            {
                # IAM policies and their attachments in a second box: every
                # one is drawn (constitution IV), and the box keeps them from
                # burying the architecture
                "operation": "group_shared_services",
                "params": {
                    "service_patterns": [
                        "aws_iam_policy.",
                        "aws_iam_role_policy.",
                        "aws_iam_role_policy_attachment.",
                        "aws_iam_policy_attachment.",
                    ],
                    "group_name": "aws_group.iam_policies",
                    "skip_contained": True,
                },
            },
            {
                # A box for these types from 3 icons. Any other type gets
                # one from AWS_REPEATED_TYPE_BOX_MINIMUM, once every resource
                # is in its network (graphmaker.group_repeated_types).
                "operation": "auto_group_by_type",
                "params": {
                    "resource_types": [
                        "aws_dynamodb_table",
                        "aws_lambda_function",
                        "aws_cloudwatch_metric_alarm",
                    ],
                    "threshold": 3,
                },
            },
        ],
    },
}
