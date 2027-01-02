# Azure Cloud Configuration for TerraVision
# Provider: Microsoft Azure (azurerm, azuread, azurestack providers)
# Architecture: Resource Groups > Virtual Networks > Subnets > Resources

# Provider metadata
PROVIDER_NAME = "Azure"
PROVIDER_PREFIX = ["azurerm_", "azuread_", "azurestack_", "azapi_"]
ICON_LIBRARY = "azure"

# Any resource names with certain prefixes are consolidated into one node
AZURE_CONSOLIDATED_NODES = [
    {
        "azurerm_public_ip": {
            "resource_name": "azurerm_public_ip.public_ip",
            "import_location": "resource_classes.azure.network",
            "edge_service": False,
        }
    },
    {
        "azurerm_application_gateway": {
            "resource_name": "azurerm_application_gateway.appgw",
            "import_location": "resource_classes.azure.network",
        }
    },
    {
        "azurerm_load_balancer": {
            "resource_name": "azurerm_load_balancer.lb",
            "import_location": "resource_classes.azure.network",
        }
    },
    # NOTE: azurerm_lb is deliberately NOT consolidated. Merging every load
    # balancer into one node hides real topology - a hub firewall design has a
    # separate external and internal NLB and collapsing them makes the traffic
    # path unreadable. Sub-resources are folded into their own parent LB by the
    # azurerm_lb handler config instead.
    {
        "azurerm_storage_share": {
            "resource_name": "azurerm_storage_share.share",
            "import_location": "resource_classes.azure.storage",
        }
    },
    {
        "azurerm_storage_share_directory": {
            "resource_name": "azurerm_storage_share.share",
            "import_location": "resource_classes.azure.storage",
        }
    },
    {
        "azurerm_storage_share_file": {
            "resource_name": "azurerm_storage_share.share",
            "import_location": "resource_classes.azure.storage",
        }
    },
    {
        "azurerm_key_vault": {
            "resource_name": "azurerm_key_vault.keyvault",
            "import_location": "resource_classes.azure.security",
        }
    },
    {
        "azurerm_monitor": {
            "resource_name": "azurerm_monitor.monitor",
            "import_location": "resource_classes.azure.management",
        }
    },
    {
        "azurerm_api_management_api": {
            "resource_name": "azurerm_api_management.apim",
            "import_location": "resource_classes.azure.integration",
        }
    },
    {
        "azurerm_api_management_logger": {
            "resource_name": "azurerm_api_management.apim",
            "import_location": "resource_classes.azure.integration",
        }
    },
    {
        "azurerm_api_management_diagnostic": {
            "resource_name": "azurerm_api_management.apim",
            "import_location": "resource_classes.azure.integration",
        }
    },
    {
        "azurerm_api_management_api_operation": {
            "resource_name": "azurerm_api_management.apim",
            "import_location": "resource_classes.azure.integration",
        }
    },
    {
        "azurerm_api_management_api_policy": {
            "resource_name": "azurerm_api_management.apim",
            "import_location": "resource_classes.azure.integration",
        }
    },
    {
        "azurerm_api_management_api_operation_policy": {
            "resource_name": "azurerm_api_management.apim",
            "import_location": "resource_classes.azure.integration",
        }
    },
]

# List of Group type nodes and order to draw them in
# Azure hierarchy: Resource Group > VNet > Subnet > NSG
AZURE_GROUP_NODES = [
    "tv_azurerm_region",  # Synthetic region box, outermost in multi-region designs
    "azurerm_resource_group",
    # Shared services box - a Cluster class, so it must be declared as a group
    # or the renderer instantiates it as a plain node and blows up on ._id
    "azurerm_group",
    "azurerm_virtual_network",
    "azurerm_subnet",
    "tv_azurerm_zone",  # Availability zones for VMSS instances
    "tv_azure_onprem",
    # Microsoft Entra ID: the tenant's directory objects, outside any resource group
    "tv_azure_entra",
]

# Generic box a terravision.yml annotation declares a logical group with
# (see AWS_LOGICAL_GROUP_NODES)
AZURE_LOGICAL_GROUP_NODES = ["azurerm_group"]

# A type with this many icons outside a network box gets its own box, and this
# many arrows between two boxes are drawn as one line (constitution QR-007;
# see AWS_REPEATED_TYPE_BOX_MINIMUM)
AZURE_REPEATED_TYPE_BOX_MINIMUM = 10
AZURE_BOX_LINK_MINIMUM = 3
AZURE_BOX_LINK_SKIP = ["shared_services"]

# Nodes to remove in simplified mode for a high-level services-only view
AZURE_SIMPLIFIED_REMOVE_NODES = [
    # Group/container nodes
    "tv_azurerm_region",
    "azurerm_resource_group",
    "azurerm_virtual_network",
    "azurerm_subnet",
    "tv_azurerm_zone",
    # Networking plumbing
    "azurerm_route_table",
    "azurerm_network_security_group",
    "azurerm_network_security_rule",
    "azurerm_network_interface",
    "azurerm_public_ip",
    "azurerm_nat_gateway",
    "azurerm_subnet_route_table_association",
    "azurerm_subnet_network_security_group_association",
    # IAM
    "azurerm_role_assignment",
    "azurerm_user_assigned_identity",
]

AZURE_SIMPLIFIED_GATEWAY_TYPES = []
AZURE_SIMPLIFIED_COMPUTE_TYPES = []

# Nodes to be drawn first inside the Azure Cloud but outside any VNets
AZURE_EDGE_NODES = [
    "azurerm_dns_zone",
    "azurerm_traffic_manager_profile",
    "azurerm_cdn_profile",
    "azurerm_firewall",
    "azurerm_application_gateway",
]

# Nodes outside Cloud boundary
# NB these must match the node types actually created (tv_azurerm_*). The old
# values silently never matched - "tv_azure_users" was missing the "rm" and
# "tv_azurerm_internet " had a trailing space - so Users and Internet were
# drawn inside the cloud boundary instead of outside it.
AZURE_OUTER_NODES = [
    "tv_azurerm_users",
    "tv_azurerm_internet",
    "tv_azurerm_server",
    "tv_azurerm_database",
    "tv_azurerm_client",
    "tv_azurerm_iot_device",
]

# Order to draw nodes - leave empty string list till last to denote everything else
AZURE_DRAW_ORDER = [
    AZURE_OUTER_NODES,
    AZURE_EDGE_NODES,
    AZURE_GROUP_NODES,
    AZURE_CONSOLIDATED_NODES,
    [""],
]

# List of prefixes where additional nodes should be created automatically
AZURE_AUTO_ANNOTATIONS = [
    {"azurerm_dns_zone": {"link": ["tv_azure_users.users"], "arrow": "reverse"}},
    {
        "azurerm_virtual_network_gateway": {
            "link": [
                "tv_azure_onprem.corporate_datacenter",
            ],
            "arrow": "forward",
        }
    },
    {
        "azurerm_public_ip": {
            "link": ["tv_azurerm_internet.internet"],
            "arrow": "forward",
        }
    },
    {
        "azurerm_public_ip": {
            "link": ["tv_azurerm_users.users"],
            "arrow": "reverse",
        }
    },
    {
        "azurerm_nat_gateway.": {
            "link": ["tv_azurerm_internet.internet"],
            "arrow": "forward",
        }
    },
    {
        "tv_azurerm_internet.internet": {
            "link": ["tv_azurerm_users.users"],
            "arrow": "reverse",
        }
    },
    {
        "azurerm_kubernetes_cluster": {
            "link": ["azurerm_container_registry.acr"],
            "arrow": "forward",
        }
    },
    {
        "azurerm_app_service": {
            "link": ["azurerm_app_service_plan.appplan"],
            "arrow": "reverse",
        }
    },
    # Entry points: what nothing else in the diagram calls is opened by the
    # users themselves. unless_called: these wait until the arrows have their
    # directions, so a load balancer, gateway or app in front is the way in
    # instead. An agent is usually called by the web app in front of it.
    {
        "azurerm_container_app.": {
            "link": ["tv_azurerm_users.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
            "only_if": {"ingress.external_enabled": [True]},
        }
    },
    {
        "azurerm_linux_web_app.": {
            "link": ["tv_azurerm_users.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
            "unless": {"public_network_access_enabled": [False]},
        }
    },
    {
        "azurerm_windows_web_app.": {
            "link": ["tv_azurerm_users.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
            "unless": {"public_network_access_enabled": [False]},
        }
    },
    {
        "azurerm_cognitive_account_project.": {
            "link": ["tv_azurerm_users.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
        }
    },
    {
        "azurerm_ai_foundry_project.": {
            "link": ["tv_azurerm_users.users"],
            "arrow": "reverse",
            "follow_forced_origin": True,
            "unless_called": True,
        }
    },
]

# Types whose arrow to an app says where it runs, not who calls it (see
# unless_called in AZURE_AUTO_ANNOTATIONS)
AZURE_NOT_CALLERS = [
    "azurerm_ai_foundry",
    "azurerm_app_service_plan",
    "azurerm_cognitive_account",
    "azurerm_container_app_environment",
    "azurerm_container_registry",
    "azurerm_service_plan",
    "azurerm_user_assigned_identity",
    "tv_azurerm_foundry",
]

# Variant icons for the same service - matches keyword in meta data and changes resource type
# Marketplace network appliances are ordinary Linux VMs as far as Terraform is
# concerned, so they draw as a generic server. The image publisher identifies
# what the VM actually is; matching on it gives the appliance its real icon.
AZURE_NODE_VARIANTS = {
    # One Terraform type for every AI service: its kind says which
    "azurerm_cognitive_account": {
        "attribute": "kind",
        "default": "",
        "values": {
            "aiservices": "tv_azurerm_foundry",
            "computervision": "tv_azurerm_vision",
            "contentsafety": "tv_azurerm_content_safety",
            "formrecognizer": "tv_azurerm_document_intelligence",
            "openai": "tv_azurerm_openai",
            "speechservices": "tv_azurerm_speech",
            "textanalytics": "tv_azurerm_language",
            "texttranslation": "tv_azurerm_translator",
        },
    },
    "azurerm_linux_virtual_machine": {
        # Marketplace publisher ids - distinctive enough to match safely, since
        # check_variant() searches the whole metadata blob rather than a
        # specific attribute
        # NB not "azurerm_firewall" - that is the managed Azure Firewall
        # service and an EDGE_NODE, which would pull the VM out of its VNET
        "paloaltonetworks": "azurerm_virtual_machine_appliance",
        "fortinet": "azurerm_virtual_machine_appliance",
        "checkpoint": "azurerm_virtual_machine_appliance",
    },
    "azurerm_virtual_machine": {
        "linux": "azurerm_linux_virtual_machine",
        "windows": "azurerm_windows_virtual_machine",
    },
    "azurerm_sql_database": {
        "basic": "azurerm_sql_database_basic",
        "standard": "azurerm_sql_database_standard",
    },
}

# Automatically reverse arrow direction for these resources when discovered through source
AZURE_REVERSE_ARROW_LIST = [
    "azurerm_resource_group.",  # Highest priority - everything belongs to a resource group
    "azurerm_virtual_network.",
    "azurerm_subnet.",
    "azurerm_network_security_group.",
    "azurerm_dns_zone",
    # A public IP is attached to a frontend rather than sitting behind it, so
    # Terraform's "the load balancer references its IP" is a dependency, not a
    # flow. Reversed, inbound traffic reads the way it actually travels:
    # users -> public IP -> load balancer -> backend NICs.
    "azurerm_public_ip.",
]

# Force certain resources to be a destination connection only - original TF node relationships only
AZURE_FORCED_DEST = [
    "azurerm_sql_database",
    "azurerm_postgresql_server",
    "azurerm_mysql_server",
    "azurerm_virtual_machine",
]

# Force certain resources to be a origin connection only - original TF node relationships only
AZURE_FORCED_ORIGIN = ["azurerm_dns_zone", "azurerm_traffic_manager_profile"]

AZURE_IMPLIED_CONNECTIONS = {
    "key_vault_id": "azurerm_key_vault",
    "storage_account_id": "azurerm_storage_account",
    "api_management_name": "azurerm_api_management",
    "eventhub_name": "azurerm_eventhub",
    "stream_analytics_job_name": "azurerm_stream_analytics_job",
}

# Special resources that need custom handling
# TODO: Migrate to config-driven approach like AWS (see resource_handler_configs_azure.py)
# For now, keeping manual dict until Azure handlers are refactored
from modules.config.resource_handler_configs_azure import (
    AZURE_PERMISSION_LINKS,
    RESOURCE_HANDLER_CONFIGS,
)

# Every handled pattern, from the handler configs
AZURE_SPECIAL_RESOURCES = {
    pattern: config.get("additional_handler_function", f"config_handler_{pattern}")
    for pattern, config in RESOURCE_HANDLER_CONFIGS.items()
}

AZURE_SHARED_SERVICES = [
    "azurerm_key_vault",
    "azurerm_monitor",
    "azurerm_log_analytics_workspace",
    "azurerm_container_registry",
    "azurerm_storage_account",
]

# Boxes that hold most of a diagram (see AWS_OUTERMOST_BOXES)
AZURE_OUTERMOST_BOXES = ["tv_azurerm_region", "azurerm_resource_group"]

AZURE_ALWAYS_DRAW_LINE = [
    "azurerm_load_balancer",
    "azurerm_application_gateway",
    "azurerm_network_interface",
    "azurerm_virtual_machine_scale_set",
    "azurerm_kubernetes_cluster",
]

AZURE_NEVER_DRAW_LINE = ["azurerm_role_assignment"]

# Identities. An arrow from one of these is a permission, in a graph written
# by hand as much as in one from Terraform: drawn dashed, and drawn even into
# the Shared Services box, where a grant usually points (Key Vault, storage).
# App registrations are not among them: roles are granted to their service
# principals, and an app's arrow to its service principal is not a grant.
AZURE_PERMISSION_SOURCES = [
    "azurerm_user_assigned_identity",
    "azuread_group",
    "azuread_service_principal",
    "azuread_user",
]

AZURE_DISCONNECT_LIST = ["azurerm_role_assignment"]

# Plumbing resources that carry no architectural meaning on a diagram. Hidden
# nodes are skipped by both relationship detection and drawing, so only list
# types whose links are represented some other way (an NSG association is
# redundant once the NSG itself is drawn against the NIC).
AZURE_HIDE_NODES = [
    "azurerm_network_security_rule",
    "azurerm_network_interface_security_group_association",
    "azurerm_subnet_network_security_group_association",
    # Peerings are drawn as a line between the two VNET boxes (AZURE_GROUP_LINKS),
    # so an icon for them as well is a duplicate that also drags spurious edges
    # onto whatever it was attached to.
    "azurerm_virtual_network_peering",
    # Individual routes are entries *inside* a route table and draw with the
    # same icon as the table itself, so showing both doubles the route icons
    # on the diagram without adding information. The route table stays.
    "azurerm_route",
    # Grants are drawn as dashed arrows from the identity to what it may use
    # (AZURE_PERMISSION_LINKS), not as nodes: their deployed names are GUIDs.
    # A role definition only names the role on those arrows.
    "azurerm_role_assignment",
    "azurerm_role_definition",
    "azuread_group_member",
    "azuread_app_role_assignment",
    "azuread_directory_role_assignment",
    "azuread_directory_role_member",
    "azuread_administrative_unit_member",
    "azuread_administrative_unit_role_member",
    "azuread_service_principal_delegated_permission_grant",
    "azuread_access_package_catalog_role_assignment",
    "azuread_privileged_access_group_assignment_schedule",
    "azuread_privileged_access_group_eligibility_schedule",
    "azuread_directory_role_eligibility_schedule_request",
    # Settings and secrets of an Entra object, drawn as part of it: an app
    # registration's passwords, certificates, redirect URIs, owners and claims
    "azuread_application_api_access",
    "azuread_application_app_role",
    "azuread_application_certificate",
    "azuread_application_fallback_public_client",
    "azuread_application_federated_identity_credential",
    "azuread_application_flexible_federated_identity_credential",
    "azuread_application_identifier_uri",
    "azuread_application_known_clients",
    "azuread_application_optional_claims",
    "azuread_application_owner",
    "azuread_application_password",
    "azuread_application_permission_scope",
    "azuread_application_pre_authorized",
    "azuread_application_redirect_uris",
    "azuread_service_principal_certificate",
    "azuread_service_principal_claims_mapping_policy_assignment",
    "azuread_service_principal_password",
    "azuread_service_principal_token_signing_certificate",
    "azuread_claims_mapping_policy",
    "azuread_authentication_strength_policy_fido2_combination_configuration",
    "azuread_authentication_strength_policy_x509_combination_configuration",
    "azuread_access_package_assignment_policy",
    "azuread_access_package_resource_catalog_association",
    "azuread_access_package_resource_package_association",
    "azuread_group_license",
    "azuread_group_role_management_policy",
    "azuread_named_location",
    "azuread_synchronization_job_provision_on_demand",
    "azuread_synchronization_secret",
    "azuread_user_flow_attribute",
    "azuread_user_license",
    # Terraform glue with no cloud presence at all
    "null_resource",
    "terraform_data",
    "time_sleep",
    "local_file",
    "random_string",
]

AZURE_ACRONYMS_LIST = [
    "vm",
    "vnet",
    "vpn",
    "nsg",
    "nic",
    "ip",
    "lb",
    "acr",
    "aks",
    "sql",
    "rg",
    "vnet",
    "api",
    "ai",
    "adf",
    "asg",
    "ddos",
    "dns",
    "dps",
    "db",
    "er",
    "ml",
    "nat",
    "vmss",
    "waf",
    "https",
    "hsm",
    "bi",
    "cdn",
    "crm",
    "erp",
    "hpc",
]

AZURE_NAME_REPLACEMENTS = {
    "foundry": "AI Foundry",
    "ai_foundry": "AI Foundry Hub",
    "ai_foundry_project": "Foundry Project",
    "cognitive_account_project": "Foundry Project",
    "cognitive_account_rai_policy": "Content Filter",
    "cognitive_deployment": "Model Deployment",
    "openai": "Azure OpenAI",
    "virtual_machine": "VM",
    "linux_virtual_machine": "Linux VM",
    "virtual_network": "VNet",
    "network_security_group": "NSG",
    "network_interface": "NIC",
    "public_ip": "Public IP",
    "resource_group": "Resource Group",
    "storage_account": "Storage",
    "sql_server": "SQL Server",
    "sql_database": "SQL DB",
    "kubernetes_cluster": "AKS",
    "container_registry": "ACR",
    "key_vault": "Key Vault",
    "app_service": "App Service",
    "function_app": "Function",
    "lb": "Load Balancer",
    # Service names, used at the start of every type of that service
    "eventhub": "Event Hub",
    "eventgrid": "Event Grid",
    "servicebus": "Service Bus",
    "mssql": "Azure SQL",
    "kusto": "Data Explorer",
    "iothub": "IoT Hub",
    "iotcentral": "IoT Central",
    "hdinsight": "HDInsight",
    "frontdoor": "Front Door",
    # Whole types whose name in full leaves no room for the resource's own name
    "active_directory_domain_service": "Entra Domain Services",
    "application_gateway": "App Gateway",
    "application_insights": "App Insights",
    "cdn_frontdoor_endpoint": "Front Door Endpoint",
    "cdn_frontdoor_firewall_policy": "Front Door WAF",
    "cdn_frontdoor_origin_group": "Front Door Origin Group",
    "cdn_frontdoor_profile": "Front Door",
    "cosmosdb_account": "CosmosDB",
    "databricks_workspace": "Databricks",
    "express_route_circuit": "ExpressRoute",
    "express_route_gateway": "ExpressRoute Gateway",
    "frontdoor_firewall_policy": "Front Door WAF",
    "function_app_flex_consumption": "Function App",
    "kubernetes_cluster_node_pool": "AKS Node Pool",
    "linux_function_app": "Function App",
    "linux_virtual_machine_scale_set": "Linux VMSS",
    "linux_web_app": "Web App",
    "log_analytics_workspace": "Log Analytics",
    "logic_app_standard": "Logic App",
    "logic_app_workflow": "Logic App",
    "monitor_diagnostic_setting": "Diagnostic Setting",
    "kusto_cluster": "Data Explorer",
    "mssql_database": "Azure SQL",
    "mssql_elasticpool": "SQL Elastic Pool",
    "mssql_managed_instance": "SQL Managed Instance",
    "mssql_virtual_machine": "SQL Server VM",
    "mysql_flexible_server": "MySQL Server",
    "network_ddos_protection_plan": "DDoS Protection",
    "network_watcher_flow_log": "Flow Log",
    "orchestrated_virtual_machine_scale_set": "VMSS",
    "postgresql_flexible_server": "PostgreSQL Server",
    "private_dns_resolver": "DNS Resolver",
    "redhat_openshift_cluster": "Red Hat OpenShift",
    "storage_container": "Blob Container",
    "storage_data_lake_gen2_filesystem": "Data Lake Gen2",
    "traffic_manager_profile": "Traffic Manager",
    "user_assigned_identity": "Managed Identity",
    "virtual_network_gateway": "VNet Gateway",
    "virtual_network_peering": "VNet Peering",
    "web_application_firewall_policy": "WAF Policy",
    "windows_function_app": "Function App",
    "windows_virtual_machine": "Windows VM",
    "windows_virtual_machine_scale_set": "Windows VMSS",
    "windows_web_app": "Web App",
    "this": "",
    "aadb2c_directory": "Entra External ID",
    "dashboard_grafana": "Managed Grafana",
    "digital_twins_instance": "Digital Twins",
    "firewall": "Azure Firewall",
    "iothub_dps": "IoT Hub DPS",
    "key_vault_managed_hardware_security_module": "Managed HSM",
    "monitor_action_group": "Action Group",
    "monitor_autoscale_setting": "Autoscale Setting",
    "netapp_volume": "NetApp Volume",
    "powerbi_embedded": "Power BI",
    "purview_account": "Microsoft Purview",
    "security_center_subscription_pricing": "Defender for Cloud",
    "sentinel_alert_rule": "Sentinel Rule",
    "sentinel_data_connector": "Sentinel Connector",
    "sentinel_log_analytics_workspace_onboarding": "Microsoft Sentinel",
    "shared_image_gallery": "Compute Gallery",
    "storage_share": "Azure Files",
    "stream_analytics_job": "Stream Analytics",
    "video_indexer_account": "Video Indexer",
}

# Configuration patterns for multi-instance resource detection
# Each pattern defines:
# - resource_types: List of Terraform resource types to check
# - trigger_attributes: Attributes that trigger expansion (e.g., "subnets", "zones")
# - also_expand_attributes: Attributes containing related resources to also expand
# - resource_pattern: Regex pattern to extract resource references from attribute values
AZURE_MULTI_INSTANCE_PATTERNS = [
    {
        "resource_types": ["azurerm_public_ip"],
        "trigger_attributes": ["zones"],
        "also_expand_attributes": [],
        "resource_pattern": r"^(.+)$",  # Match plain zone strings: ["1", "2", "3"]
        "description": "Azure Load Balancer with multiple zones",
    },
    {
        "resource_types": [
            "azurerm_linux_virtual_machine_scale_set",
            "azurerm_windows_virtual_machine_scale_set",
        ],
        "trigger_attributes": ["zones"],
        "also_expand_attributes": [],
        "resource_pattern": r"^(.+)$",  # Match plain zone strings ["1", "2", "3"]
        "description": "Azure VM Scale Set with multiple zones",
    },
    {
        "resource_types": ["azurerm_kubernetes_cluster_node_pool"],
        "trigger_attributes": ["zones"],
        "also_expand_attributes": [],
        "resource_pattern": r"^(.+)$",  # Match plain zone strings ["1", "2", "3"]
        "description": "Azure Kubernetes Service node pool with multiple zones",
    },
    # Add more Azure patterns as needed
]

# Replace with your OLLAMA server IP and port number
OLLAMA_HOST = "http://localhost:11434"

# Default Ollama model used by --ai-annotate ollama. Must be already
# pulled to the local Ollama server (`ollama pull <model>`). Any model
# the server has installed is valid — llama3, mistral, qwen2.5,
# llama3.1, etc.
OLLAMA_MODEL = "llama3"

# Resources that describe a relationship between two whole groups rather than
# anything inside them. Rendered as an edge clipped to both group boundaries
# instead of an icon sitting inside one of them (see _draw_group_links).
AZURE_GROUP_LINKS = [
    {
        "resource_type": "azurerm_virtual_network_peering",
        # Which group declares the link, and which it points at. Both are needed
        # because graph parentage cannot be trusted to say which is which.
        "local_attribute": "virtual_network_name",
        "icon": "resource_images/azure/other/peerings.png",
        "remote_attribute": "remote_virtual_network_id",
        "label": "peering",
    },
]


# Nodes whose links always carry traffic both ways, so they are drawn with a
# two-way arrow regardless of which direction Terraform happened to express.
# The internet is a medium rather than a destination - a resource reaching out
# and a user coming in are the same line - and a site-to-site VPN tunnel is
# bidirectional by definition.
AZURE_BIDIRECTIONAL_NODES = ["tv_azurerm_internet", "tv_azure_onprem"]

# A NAT lets traffic out and nothing in, so its arrow to the internet is one-way
AZURE_OUTBOUND_ONLY_NODES = ["azurerm_nat_gateway"]


# What a type is, for the shared graph code (graphmaker._types_on_any_cloud)

# Data sources that only look a value up and are never drawn
AZURE_LOOKUP_DATA_SOURCE_TYPES = [
    "azurerm_client_config",
    "azurerm_role_definition",
    "azurerm_platform_image",
    "azurerm_shared_image_version",
]

# Data sources whose id is only a scope or container, so a reference to one is
# not drawn as an arrow
AZURE_UNLINKED_DATA_SOURCE_TYPES = [
    "azurerm_virtual_network",
    "azurerm_subscription",
    "azurerm_resource_group",
]
