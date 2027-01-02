# GCP Cloud Configuration for TerraVision
# Provider: Google Cloud Platform (google provider)
# Architecture: Projects > VPC (Global) > Subnets (Regional) > Resources

# Provider metadata
PROVIDER_NAME = "GCP"
PROVIDER_PREFIX = ["google_"]
ICON_LIBRARY = "gcp"

# Any resource names with certain prefixes are consolidated into one node
GCP_CONSOLIDATED_NODES = [
    {
        "google_compute_firewall": {
            "resource_name": "google_compute_firewall.firewall",
            "import_location": "resource_classes.gcp.network",
            "edge_service": False,
        }
    },
    {
        "google_compute_address": {
            "resource_name": "google_compute_address.external_ip",
            "import_location": "resource_classes.gcp.network",
            "edge_service": False,
        }
    },
    {
        "google_compute_forwarding_rule": {
            "resource_name": "google_compute_forwarding_rule.lb",
            "import_location": "resource_classes.gcp.network",
        }
    },
    {
        "google_kms_key_ring": {
            "resource_name": "google_kms_key_ring.kms",
            "import_location": "resource_classes.gcp.security",
        }
    },
    {
        "google_logging": {
            "resource_name": "google_logging_project_sink.logging",
            "import_location": "resource_classes.gcp.management",
        }
    },
]


# List of Group type nodes and order to draw them in
# TerraVision GCP hierarchy: Account > Project > VPC > Region > Subnet > Zone > InstanceGroup > Resources
# NOTE: GCP subnets are regional resources. This means a single subnet can span across all zones within its parent region
# See research.md for complete nesting hierarchy
# NOTE: tv_ prefix = TerraVision synthetic nodes (not real Terraform resources)
GCP_GROUP_NODES = [
    # Top-level zones
    "tv_gcp_account",
    "google_project",
    "tv_gcp_users",
    "tv_gcp_system",
    # Within User/System
    "tv_gcp_infra_system2",
    "tv_gcp_onprem",
    "tv_gcp_external_saas",
    "tv_gcp_external_data",
    "tv_gcp_external_3p",
    "tv_gcp_external_1p",
    # Within System (external services)
    "tv_gcp_external_saas",
    "tv_gcp_external_data",
    "tv_gcp_external_3p",
    "tv_gcp_external_1p",
    # Within Project - Load Balancer group is at project level (edge service)
    "tv_gcp_load_balancer",  # Synthetic - groups LB components (forwarding_rule, proxy, url_map, backend_service, health_check)
    "google_compute_network",
    "tv_gcp_logical_group",
    "tv_gcp_region",  # Synthetic - created by resource handlers from subnet metadata
    "google_container_cluster",
    # Within Region/LogicalGroup - Subnet is regional, contains zones
    "google_compute_subnetwork",
    # Within Subnet - Zone contains instances
    "tv_gcp_zone",  # Synthetic - created by resource handlers from instance metadata
    "google_compute_firewall",
    # Within Firewall/InstanceGroup
    "google_compute_instance_group",
    # Note: IGMs are NOT groups - they're management nodes that point to instances (like load balancers)
    "tv_gcp_replica_pool",
    # Within K8s cluster
    "google_container_node_pool",
    "tv_gcp_k8s_pod",
    # Any level (special)
    "tv_gcp_optional",
]

# Generic box a terravision.yml annotation declares a logical group with
# (see AWS_LOGICAL_GROUP_NODES)
GCP_LOGICAL_GROUP_NODES = ["tv_gcp_logical_group"]

# A type with this many icons outside a network box gets its own box, and this
# many arrows between two boxes are drawn as one line (constitution QR-007;
# see AWS_REPEATED_TYPE_BOX_MINIMUM)
GCP_REPEATED_TYPE_BOX_MINIMUM = 10
GCP_BOX_LINK_MINIMUM = 3
GCP_BOX_LINK_SKIP = ["shared_services"]

# Nodes to remove in simplified mode for a high-level services-only view
GCP_SIMPLIFIED_REMOVE_NODES = [
    # Group/container nodes
    "tv_gcp_account",
    "google_project",
    "google_compute_network",
    "tv_gcp_region",
    "google_compute_subnetwork",
    "tv_gcp_zone",
    "google_compute_firewall",
    # Networking plumbing
    "google_compute_route",
    "google_compute_router",
    "google_compute_router_nat",
    "google_compute_address",
    "google_compute_global_address",
    # IAM
    "google_project_iam_member",
    "google_project_iam_binding",
    "google_service_account",
    "google_service_account_iam_member",
]

GCP_SIMPLIFIED_GATEWAY_TYPES = []
GCP_SIMPLIFIED_COMPUTE_TYPES = []

# Nodes to be drawn first inside the GCP Cloud but outside any VPCs
GCP_EDGE_NODES = [
    "google_dns_managed_zone",
    "google_compute_global_forwarding_rule",
    "google_cdn_backend_bucket",
    "google_compute_vpn_gateway",
]

# Nodes outside Cloud boundary
GCP_OUTER_NODES = [
    "tv_gcp_users",
    "tv_gcp_users_icon",
    "tv_gcp_onprem",
    "tv_gcp_external_saas",
    "tv_gcp_external_data",
    "tv_gcp_external_3p",
    "tv_gcp_external_1p",
    "tv_gcp_internet",
    "tv_gcp_server",
    "tv_gcp_database",
    "tv_gcp_client",
    "tv_gcp_iot_device",
]

# Order to draw nodes - leave empty string list till last to denote everything else
GCP_DRAW_ORDER = [
    GCP_OUTER_NODES,
    GCP_EDGE_NODES,
    GCP_GROUP_NODES,
    GCP_CONSOLIDATED_NODES,
    [""],
]

# List of prefixes where additional nodes should be created automatically
GCP_AUTO_ANNOTATIONS = [
    {
        "google_dns_managed_zone": {
            "link": ["tv_gcp_users_icon.users"],
            "arrow": "reverse",
        }
    },
    {
        "google_compute_vpn_gateway": {
            "link": [
                "tv_gcp_onprem.corporate_datacenter",
            ],
            "arrow": "forward",
        }
    },
    {
        "google_compute_address": {
            "link": ["tv_gcp_internet.internet"],
            "arrow": "forward",
            "unless": {"address_type": ["INTERNAL"]},
        }
    },
    # A private Cloud NAT translates between networks, not to the internet.
    # Cloud Router gets no such link: it only exchanges routes
    {
        "google_compute_router_nat": {
            "link": ["tv_gcp_internet.internet"],
            "arrow": "forward",
            "unless": {"type": ["PRIVATE"]},
        }
    },
    {
        "google_container_cluster": {
            "link": ["google_container_registry.gcr"],
            "arrow": "forward",
        }
    },
    {
        "google_cloud_run_service": {
            "link": ["google_storage_bucket.artifacts"],
            "arrow": "forward",
        }
    },
    {
        "google_compute_instance": {
            "link": ["google_logging_project_sink.logging"],
            "arrow": "forward",
        }
    },
    {
        "google_compute_global_forwarding_rule": {
            "link": ["tv_gcp_users_icon.users"],
            "arrow": "reverse",
        }
    },
    # Entry points: what nothing else in the diagram calls is opened by the
    # users themselves. unless_called: these wait until the arrows have their
    # directions, so a load balancer, gateway or app in front is the way in
    # instead. An agent is usually called by the web app in front of it,
    # while people talk to a Dialogflow or CX Agent Studio agent themselves.
    {
        "google_cloud_run_v2_service.": {
            "link": ["tv_gcp_users_icon.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
            "unless": {
                "ingress": [
                    "INGRESS_TRAFFIC_INTERNAL_ONLY",
                    "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER",
                ]
            },
        }
    },
    {
        "google_vertex_ai_reasoning_engine.": {
            "link": ["tv_gcp_users_icon.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
        }
    },
    {
        "google_dialogflow_agent.": {
            "link": ["tv_gcp_users_icon.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
        }
    },
    {
        "google_dialogflow_cx_agent.": {
            "link": ["tv_gcp_users_icon.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
        }
    },
    {
        "google_ces_app.": {
            "link": ["tv_gcp_users_icon.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
        }
    },
    {
        "google_discovery_engine_chat_engine.": {
            "link": ["tv_gcp_users_icon.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
        }
    },
]

# Types whose arrow to an app says where it runs, not who calls it (see
# unless_called in GCP_AUTO_ANNOTATIONS)
GCP_NOT_CALLERS = [
    "google_artifact_registry_repository",
    "google_container_registry",
]

# Variant icons for the same service - matches keyword in meta data and changes resource type
GCP_NODE_VARIANTS = {
    "google_compute_instance": {
        "n1": "google_compute_instance_n1",
        "n2": "google_compute_instance_n2",
    },
    "google_sql_database_instance": {
        "mysql": "google_sql_mysql",
        "postgres": "google_sql_postgres",
    },
    # Hyperdisk has its own product icon; the disk type says which it is
    "google_compute_disk": {
        "attribute": "type",
        "values": {
            "hyperdisk-balanced": "google_compute_disk_hyperdisk",
            "hyperdisk-balanced-high-availability": "google_compute_disk_hyperdisk",
            "hyperdisk-extreme": "google_compute_disk_hyperdisk",
            "hyperdisk-ml": "google_compute_disk_hyperdisk",
            "hyperdisk-throughput": "google_compute_disk_hyperdisk",
        },
    },
}

# Automatically reverse arrow direction for these resources when discovered through source
# NOTE: Do NOT add google_project to this list - Projects are containers that should be drawn
# first and contain VPCs/resources, not have reversed arrows pointing into them.
GCP_REVERSE_ARROW_LIST = [
    "google_dns_managed_zone",
    "google_compute_network.",
    "google_compute_subnetwork.",
    "google_compute_firewall.",
]

# Force certain resources to be a destination connection only - original TF node relationships only
GCP_FORCED_DEST = [
    "google_sql_database_instance",
    "google_compute_instance.",  # Note: trailing dot to avoid matching instance_group_manager
    "google_storage_bucket",
]

# Force certain resources to be a origin connection only - original TF node relationships only
GCP_FORCED_ORIGIN = ["google_dns_managed_zone", "google_compute_global_forwarding_rule"]

# Workloads that reach the internet through Cloud NAT when their subnet has
# it: the attribute that names the subnet, and what their plan must say
# (only_if: one of these values; unless_set: not there at all). A VM with an
# external address goes out on its own, and Cloud Run sends only private
# traffic through the network unless told otherwise.
GCP_NAT_LABEL = "Outbound only"
GCP_NAT_WORKLOADS = {
    "google_compute_instance.": {
        "network": "network_interface",
        "unless_set": "network_interface.access_config",
    },
    "google_compute_instance_group_manager.": {
        "network": "network_interface",
        "unless_set": "network_interface.access_config",
    },
    "google_compute_region_instance_group_manager.": {
        "network": "network_interface",
        "unless_set": "network_interface.access_config",
    },
    "google_cloud_run_v2_service.": {
        "network": "template",
        "only_if": {"template.vpc_access.egress": ["ALL_TRAFFIC"]},
    },
    "google_cloud_run_v2_job.": {
        "network": "template",
        "only_if": {"template.template.vpc_access.egress": ["ALL_TRAFFIC"]},
    },
}

GCP_IMPLIED_CONNECTIONS = {
    "kms_key_name": "google_kms_crypto_key",
    "service_account": "google_service_account",
}

# Special resources that need custom handling
# Config-driven approach using resource_handler_configs_gcp.py
from modules.config.resource_handler_configs_gcp import (  # noqa: E402
    GCP_LOAD_BALANCER_COMPONENTS,
    RESOURCE_HANDLER_CONFIGS,
)

# Every handled pattern, from the handler configs
GCP_SPECIAL_RESOURCES = {
    pattern: config.get("additional_handler_function", f"config_handler_{pattern}")
    for pattern, config in RESOURCE_HANDLER_CONFIGS.items()
}

GCP_SHARED_SERVICES = [
    "google_kms_key_ring",
    "google_logging_project_sink",
    "google_monitoring_dashboard",
    "google_container_registry",
    "google_secret_manager_secret",
]

# Boxes that hold most of a diagram (see AWS_OUTERMOST_BOXES)
GCP_OUTERMOST_BOXES = ["tv_gcp_account", "google_project", "tv_gcp_region"]

# Arrow labels have no white ground on Google Cloud's blue: each is drawn in its
# flow's colour where that reads on the box behind it, else in whichever of
# these does (white on the blue, dark blue on white and pale boxes)
GCP_EDGE_LABEL_COLORS = ["#FFFFFF", "#174EA6"]

GCP_ALWAYS_DRAW_LINE = [
    "google_compute_forwarding_rule",
    "google_compute_backend_service",
    "google_container_node_pool",
    "google_compute_instance_group",
]

GCP_NEVER_DRAW_LINE = ["google_project_iam_member"]

GCP_DISCONNECT_LIST = ["google_project_iam_member"]

GCP_ACRONYMS_LIST = [
    "gcp",
    "gce",
    "gcs",
    "vpn",
    "gke",
    "gcr",
    "vpc",
    "ip",
    "lb",
    "sql",
    "kms",
    "iam",
    "api",
    "vm",
    "db",
    "sql",
    "cpu",
    "gpu",
    "ssl",
    "us",
    "eu",
    "igm",
    "url",
    "http",
    "ai",
    "cx",
    "https",
    "nat",
    "ha",
    "ca",
    "cdn",
    "crm",
    "dlp",
    "dms",
    "dns",
    "erp",
    "iap",
    "ml",
    "mqtt",
    "psc",
    "scc",
    "cdc",
    "cmek",
    "ngfw",
]

# Drawn as nothing: plumbing with no architectural meaning. Like the AWS list,
# these stay in the graph and are only left out of the drawing.
GCP_HIDE_NODES = [
    # Who may invoke a Cloud Run service: a grant, not a resource
    "google_cloud_run_service_iam_member",
]

GCP_NAME_REPLACEMENTS = {
    "ces_agent": "CX Agent",
    "dialogflow_cx_agent": "Dialogflow CX Agent",
    "dialogflow_cx_flow": "Dialogflow CX Flow",
    "dialogflow_cx_playbook": "Dialogflow CX Playbook",
    "dialogflow_cx_tool": "Dialogflow CX Tool",
    "dialogflow_cx_webhook": "Dialogflow CX Webhook",
    "discovery_engine_data_store": "Vertex AI Search Data",
    "discovery_engine_search_engine": "Vertex AI Search App",
    "vertex_ai_endpoint_with_model_garden_deployment": "Model Garden Model",
    "vertex_ai_reasoning_engine": "Vertex AI Agent Engine",
    "compute_instance": "VM Instance",
    "compute_network": "VPC",
    "compute_subnetwork": "Subnet",
    "compute_firewall": "Firewall",
    "compute_address": "External IP",
    "container_cluster": "GKE Cluster",
    "storage_bucket": "Cloud Storage",
    "sql_database_instance": "Cloud SQL",
    "sql_postgres": "Cloud SQL Postgres",
    "sql_mysql": "Cloud SQL MySQL",
    "kms_key_ring": "KMS",
    "pubsub_topic": "Pub/Sub",
    "bigquery_dataset": "BigQuery",
    "cloud_run_service": "Cloud Run",
    "cloudfunctions_function": "Cloud Function",
    "service_account": "Service Account",
    "compute_instance_group_manager": "Instance Group Manager",
    "compute": "",
    # Names as Google Cloud writes them, short enough to leave room for the resource's own
    "app_engine_application": "App Engine",
    "app_engine_flexible_app_version": "App Engine",
    "app_engine_standard_app_version": "App Engine",
    "artifact_registry_repository": "Artifact Registry",
    "cloud_run_v2_job": "Cloud Run Job",
    "cloud_run_v2_service": "Cloud Run",
    "cloud_run_v2_worker_pool": "Cloud Run Worker Pool",
    "clouddeploy_delivery_pipeline": "Cloud Deploy",
    "cloudfunctions2_function": "Cloud Function",
    "composer_environment": "Cloud Composer",
    "compute_interconnect_attachment": "VLAN Attachment",
    "compute_router": "Cloud Router",
    "compute_router_nat": "Cloud NAT",
    "container_node_pool": "GKE Node Pool",
    "memorystore_instance": "Memorystore",
    "pubsub_subscription": "Subscription",
    "vertex_ai_featurestore": "Feature Store",
    "vpc_access_connector": "VPC Connector",
    "this": "",
    "access_context_manager_service_perimeter": "Service Perimeter",
    "apigee_instance": "Apigee",
    "bigtable_instance": "Bigtable",
    "cloud_asset_folder_feed": "Asset Feed",
    "cloud_scheduler_job": "Cloud Scheduler",
    "cloudbuild_trigger": "Cloud Build",
    "compute_ha_vpn_gateway": "HA VPN",
    "compute_security_policy": "Cloud Armor",
    "compute_target_http_proxy": "HTTP Proxy",
    "compute_target_https_proxy": "HTTPS Proxy",
    "dataflow_flex_template_job": "Dataflow",
    "dataflow_job": "Dataflow",
    "dns_managed_zone": "Cloud DNS",
    "document_ai_processor": "Document AI",
    "eventarc_trigger": "Eventarc",
    "filestore_instance": "Filestore",
    "firestore_database": "Firestore",
    "iap_client": "IAP",
    "identity_platform_config": "Identity Platform",
    "identity_platform_tenant": "Identity Platform",
    "kms_crypto_key": "KMS Key",
    "logging_metric": "Log Metric",
    "logging_organization_sink": "Org Log Sink",
    "logging_project_bucket_config": "Log Bucket",
    "logging_project_sink": "Log Sink",
    "looker_instance": "Looker",
    "lustre_instance": "Managed Lustre",
    "monitoring_alert_policy": "Alert Policy",
    "monitoring_dashboard": "Dashboard",
    "monitoring_notification_channel": "Notification Channel",
    "monitoring_uptime_check_config": "Uptime Check",
    "network_security_firewall_endpoint": "Cloud NGFW",
    "privateca_certificate_authority": "CA Service",
    "redis_instance": "Memorystore",
    "scc_notification_config": "SCC Notification",
    "spanner_instance": "Spanner",
    "transcoder_job": "Transcoder",
    "vertex_ai_feature_online_store": "Feature Store",
    "video_transcoder_job_template": "Transcoder Template",
    "workbench_instance": "Workbench",
    "workflows_workflow": "Workflows",
    "workstations_workstation_cluster": "Workstations",
    "cloudbuildv2": "Cloud Build",
}

# Configuration patterns for multi-instance resource detection
# Each pattern defines:
# - resource_types: List of Terraform resource types to check
# - trigger_attributes: Attributes that trigger expansion (e.g., "subnets", "zones")
# - also_expand_attributes: Attributes containing related resources to also expand
# - resource_pattern: Regex pattern to extract resource references from attribute values
GCP_MULTI_INSTANCE_PATTERNS = [
    {
        "resource_types": [
            "google_compute_instance_group_manager",
            "google_compute_region_instance_group_manager",
        ],
        "trigger_attributes": ["zones", "target_pools"],
        "also_expand_attributes": [],
        "resource_pattern": r'"([^"]+)"',
        "description": "GCP Instance Group Manager with multiple zones",
    },
    {
        "resource_types": ["google_compute_forwarding_rule"],
        "trigger_attributes": ["target"],
        "also_expand_attributes": [],
        "resource_pattern": r"\$\{(google_\w+\.\w+)",
        "description": "GCP Forwarding Rule with target pool",
    },
    # Add more GCP patterns as needed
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
GCP_GROUP_LINKS = [
    {
        "resource_type": "google_compute_network_peering",
        "local_attribute": "network",
        "remote_attribute": "peer_network",
        "label": "peering",
    },
]

# Nodes whose links always carry traffic both ways, so they are drawn with a
# two-way arrow regardless of which direction Terraform happened to express.
# The internet is a medium rather than a destination - a resource reaching out
# and a user coming in are the same line - and a site-to-site VPN tunnel is
# bidirectional by definition.
GCP_BIDIRECTIONAL_NODES = ["tv_gcp_internet"]

# A NAT lets traffic out and nothing in, so its arrow to the internet is one-way
GCP_OUTBOUND_ONLY_NODES = ["google_compute_router_nat"]


# What a type is, for the shared graph code (graphmaker._types_on_any_cloud)

# Data sources that only look a value up and are never drawn
GCP_LOOKUP_DATA_SOURCE_TYPES = [
    "google_project",
    "google_client_config",
    "google_client_openid_userinfo",
    "google_compute_zones",
    "google_compute_image",
    "google_container_engine_versions",
    "google_iam_policy",
]

# Data sources whose id is only a scope or container, so a reference to one is
# not drawn as an arrow
GCP_UNLINKED_DATA_SOURCE_TYPES = ["google_compute_network", "google_project"]
