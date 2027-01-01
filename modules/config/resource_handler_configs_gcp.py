"""GCP resource handler configurations for TerraVision.

This module defines configuration-driven resource handlers for GCP.
Each configuration specifies how a resource type should be processed,
including transformations to apply and custom handler functions to run.

Handler Types:
- Pure Config-Driven: Only uses declarative transformation building blocks
- Hybrid: Uses transformations + custom Python function
- Pure Function: Uses only custom Python code

See AGENTS.md for detailed documentation on the handler architecture.
"""

# Resources that should be grouped together into a "Load Balancer" zone
# These form a logical load balancer unit
GCP_LOAD_BALANCER_COMPONENTS = [
    # Global HTTP(S) LB components
    "google_compute_global_forwarding_rule",
    "google_compute_target_http_proxy",
    "google_compute_target_https_proxy",
    "google_compute_url_map",
    "google_compute_backend_service",
    "google_compute_health_check",
    "google_compute_global_address",
    # Regional/Network LB components
    "google_compute_region_backend_service",
    "google_compute_target_pool",
    "google_compute_http_health_check",
]

# Resource handler configurations for GCP resources
# Maps Terraform resource types to their handler configurations
RESOURCE_HANDLER_CONFIGS = {
    "google_compute_route": {
        "description": "Pure Config-Driven: Give each subnet its own copy of a route shared with its siblings - a node can only be drawn in one cluster, so sharing leaves the other subnets empty and they drift out of their parent",
        "transformations": [
            {
                "operation": "expand_shared_children",
                "params": {
                    "parent_pattern": "google_compute_subnetwork.",
                    "child_pattern": "google_compute_route.",
                },
            },
        ],
    },
    "google_compute_subnetwork": {
        "description": "Pure Config-Driven: Create region nodes and link to subnets (VPC→Subnet becomes VPC→Region→Subnet)",
        "transformations": [
            # Insert Region nodes between VPC and subnet
            # This transformer handles both unlinking and relinking in one operation
            {
                "operation": "insert_intermediate_node",
                "params": {
                    # Each network or subnet gets its own region or zone box
                    "one_per_parent": True,
                    "parent_pattern": "google_compute_network",
                    "child_pattern": "google_compute_subnetwork",
                    "intermediate_node_generator": "generate_region_node_name",
                    "plan_metadata_keys": ["region", "location"],
                    "create_if_missing": True,
                },
            },
        ],
    },
    "google_compute_instance": {
        "description": "Pure Config-Driven: Create zone nodes and link to instances (Subnet→Instance becomes Subnet→Zone→Instance)",
        "transformations": [
            # Insert Zone nodes between subnet/region and instance
            # This handles the case where instances point directly to subnets
            {
                "operation": "insert_intermediate_node",
                "params": {
                    # Each network or subnet gets its own region or zone box
                    "one_per_parent": True,
                    "parent_pattern": "google_compute_subnetwork",
                    "child_pattern": "google_compute_instance.",
                    "intermediate_node_generator": "generate_zone_node_name",
                    "plan_metadata_keys": ["zone"],
                    "create_if_missing": True,
                },
            },
        ],
    },
    "google_container_cluster": {
        "description": "Pure Config-Driven: Create region nodes and link to GKE clusters (GKE is regional)",
        "transformations": [
            # Insert Region nodes between VPC and GKE cluster
            # GKE clusters are regional resources
            {
                "operation": "insert_intermediate_node",
                "params": {
                    # Each network or subnet gets its own region or zone box
                    "one_per_parent": True,
                    "parent_pattern": "google_compute_network",
                    "child_pattern": "google_container_cluster",
                    "intermediate_node_generator": "generate_region_node_name",
                    "plan_metadata_keys": ["region", "location"],
                    "create_if_missing": True,
                },
            },
        ],
    },
    "google_compute_instance_group_manager": {
        "description": "Pure Function: Link IGMs to zones under their associated subnets (traces template→subnet relationships)",
        "handler_execution_order": "before",  # Run BEFORE templates moved to regions, so we can trace subnet→template→IGM
        "additional_handler_function": "gcp_link_igms_to_subnet_zones",
        "transformations": [],
    },
    "google_compute_region_instance_group_manager": {
        "description": "Pure Config-Driven: Create region nodes and link to regional instance group managers",
        "transformations": [
            # Insert Region nodes between VPC and regional instance group manager
            {
                "operation": "insert_intermediate_node",
                "params": {
                    # Each network or subnet gets its own region or zone box
                    "one_per_parent": True,
                    "parent_pattern": "google_compute_network",
                    "child_pattern": "google_compute_region_instance_group_manager",
                    "intermediate_node_generator": "generate_region_node_name",
                    "plan_metadata_keys": ["region", "location"],
                    "create_if_missing": True,
                },
            },
        ],
    },
    "google_compute_instance_template": {
        "description": "Pure Config-Driven: Move instance templates from subnets up to their region (templates are regional, not zonal)",
        "transformations": [
            {
                "operation": "move_to_vpc_parent",
                "params": {
                    "resource_pattern": "google_compute_instance_template.",
                    "container_pattern": "google_compute_subnetwork.",
                    "parent_pattern": "tv_gcp_region.",
                    "through_pattern": "tv_gcp_zone.",
                },
            },
        ],
    },
    # NOTE: google_compute_firewall is in GROUP_NODES list in cloud_config_gcp.py
    # It renders as a grouping zone with hex color #FBE9E7 (peach)
    # No special handler needed - standard group rendering applies
    #
    # Load Balancer grouping - groups all LB components into a tv_gcp_load_balancer zone
    "google_compute_global_forwarding_rule": {
        "description": "Pure Config-Driven: Box a load balancer's parts (forwarding rule, proxies, URL map, backend service, health check, address) together",
        "transformations": [
            {
                # Arrows into the parts from outside the box are dropped, so
                # the load balancer is entered through its forwarding rule;
                # arrows from the parts to their backends stay
                "operation": "move_into_group",
                "params": {
                    "resource_pattern": GCP_LOAD_BALANCER_COMPONENTS,
                    "group_name": "tv_gcp_load_balancer.http_load_balancer",
                    "detach_incoming": True,
                    # A box per load balancer, however many share a health
                    # check (issue #346)
                    "entry_patterns": ["google_compute_global_forwarding_rule"],
                    "shared_patterns": [
                        "google_compute_health_check",
                        "google_compute_http_health_check",
                    ],
                },
            },
        ],
    },
    # Runs last: sweeps up services that belong to no network boundary so they
    # stop floating loose around the diagram, as on AWS and Azure
    "google_": {
        "description": "Pure Config-Driven: Group shared services into a single Shared Services box",
        "transformations": [
            {
                "operation": "group_shared_services",
                "params": {
                    "service_patterns": [
                        "google_kms_key_ring",
                        "google_kms_crypto_key",
                        "google_secret_manager_secret",
                        "google_artifact_registry_repository",
                        "google_container_registry",
                        "google_logging_",
                        "google_monitoring_",
                    ],
                    "group_name": "tv_gcp_logical_group.shared_services",
                    # No AWS IAM node on a Google Cloud diagram
                    "always_include": "",
                    "skip_contained": True,
                    # A box around one icon says nothing
                    "minimum": 2,
                },
            },
        ],
    },
}
