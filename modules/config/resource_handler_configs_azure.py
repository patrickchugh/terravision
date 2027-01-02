"""Azure resource handler configurations.

Defines transformation pipelines for Azure resources.
Patterns support wildcards via substring matching.
"""

# Resources that grant one thing access to another. Each is drawn as a dashed
# arrow from the identity (from_attribute) to what it may use (to_attribute),
# labelled with label_attribute's value or the fixed label, instead of as a
# node. A principal that is a resource's own (system-assigned) identity draws
# the arrow from that resource. Scopes that are boxes (a resource group, a
# subscription) draw nothing: an arrow cannot end on a box.
AZURE_PERMISSION_LINKS = [
    {
        "resource_type": "azurerm_role_assignment",
        "from_attribute": "principal_id",
        "to_attribute": "scope",
        # A custom role is named by its azurerm_role_definition's name
        "label_attribute": "role_definition_name",
        "label_reference": "role_definition_id",
    },
    {
        "resource_type": "azuread_group_member",
        "from_attribute": "member_object_id",
        "to_attribute": "group_object_id",
        "label": "member",
    },
    {
        "resource_type": "azuread_app_role_assignment",
        "from_attribute": "principal_object_id",
        "to_attribute": "resource_object_id",
        "label": "app role",
    },
    {
        "resource_type": "azuread_directory_role_assignment",
        "from_attribute": "principal_object_id",
        "to_attribute": "role_id",
        "label": "assigned",
    },
]

# An agent platform: the AI account (Azure AI Foundry, Azure OpenAI), its
# projects, models and connections, and the older hub and its projects
AZURE_AI_PLATFORM_TYPES = [
    "azurerm_ai_foundry",
    "azurerm_ai_services",
    "azurerm_cognitive_account",
    "azurerm_cognitive_deployment",
]

# What sends its outbound traffic through the NAT gateway of its subnet; part
# of the type name, so "virtual_machine" covers Linux, Windows and scale sets
AZURE_NAT_WORKLOADS = [
    "virtual_machine",
    "azurerm_kubernetes_cluster.",
    "azurerm_container_app_environment.",
    "azurerm_container_group.",
]

RESOURCE_HANDLER_CONFIGS = {
    "azurerm_virtual_network": {
        "description": "Pure Config-Driven: Draw each subnet in the virtual network its virtual_network_name refers to, and nowhere else",
        "transformations": [
            {
                "operation": "place_by_reference",
                "params": {
                    "child_patterns": ["azurerm_subnet."],
                    "attribute": "virtual_network_name",
                    "parent_type": "azurerm_virtual_network",
                    "only_parent": True,
                },
            },
        ],
    },
    # NSG: resolve association resources into connections, place NSG in subnet as a node
    "azurerm_network_security_group": {
        "description": "Hybrid: Draw NSGs inside the subnets and on the NICs their association resources name, and mark them as badges",
        # The association resource is the only link between a subnet (or
        # NIC) and its NSG: the two both point at it, which becomes a direct
        # link before it is deleted. The function then records badges.
        "additional_handler_function": "azure_handle_nsg",
        "transformations": [
            {
                "operation": "link_via_common_connection",
                "params": {
                    "source_pattern": "azurerm_subnet.",
                    "target_pattern": "azurerm_network_security_group.",
                    "remove_shared_connection": True,
                },
            },
            {
                "operation": "delete_nodes",
                "params": {
                    "resource_pattern": "azurerm_subnet_network_security_group_association."
                },
            },
            {
                "operation": "link_via_common_connection",
                "params": {
                    "source_pattern": "azurerm_network_security_group.",
                    "target_pattern": "azurerm_network_interface.",
                    "remove_shared_connection": True,
                },
            },
            {
                "operation": "delete_nodes",
                "params": {
                    "resource_pattern": "azurerm_network_interface_security_group_association."
                },
            },
        ],
    },
    # A NAT gateway is joined to its subnets and public IPs by association
    # resources, which have no icon. What runs in a subnet sends its outbound
    # traffic through the subnet's NAT gateway, even with a public IP of its own
    "azurerm_nat_gateway": {
        "description": "Pure Config-Driven: Point what runs in a subnet at the NAT gateway its association names, and drop the association resources",
        "transformations": [
            {
                "operation": "link_peers_via_intermediary",
                "params": {
                    "intermediary_pattern": "azurerm_subnet.",
                    "source_pattern": in_subnet,
                    "target_pattern": "azurerm_subnet_nat_gateway_association.",
                    "remove_intermediary": False,
                },
            }
            for in_subnet in ("azurerm_network_interface.", *AZURE_NAT_WORKLOADS)
        ]
        + [
            # A VM is in the subnet of its network interface
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "virtual_machine",
                    "intermediate_pattern": "azurerm_network_interface.",
                    "target_pattern": "azurerm_subnet_nat_gateway_association.",
                    "remove_intermediate": False,
                },
            },
        ]
        + [
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": workload,
                    "intermediate_pattern": "azurerm_subnet_nat_gateway_association.",
                    "target_pattern": "azurerm_nat_gateway.",
                    "remove_intermediate": False,
                },
            }
            for workload in AZURE_NAT_WORKLOADS
        ]
        + [
            # It sends that traffic out from its public IPs
            {
                "operation": "link_via_common_connection",
                "params": {
                    "source_pattern": "azurerm_nat_gateway.",
                    "target_pattern": address,
                    "remove_shared_connection": False,
                },
            }
            for address in ("azurerm_public_ip.", "azurerm_public_ip_prefix.")
        ]
        + [
            {
                "operation": "delete_nodes",
                "params": {"resource_pattern": f"azurerm_{association}."},
            }
            for association in (
                "subnet_nat_gateway_association",
                "nat_gateway_public_ip_association",
                "nat_gateway_public_ip_prefix_association",
            )
        ],
    },
    # Load balancers keep their own identity (external vs internal matters), so
    # instead of consolidating them we fold each LB's own sub-resources into it
    "azurerm_lb": {
        "description": "Pure Config-Driven: Collapse LB backend pools and NIC associations into a direct LB to NIC link, and drop probes and rules",
        "transformations": [
            # A backend pool is an implementation detail, so whatever it points
            # at belongs on the LB itself. Empty target_pattern matches every
            # child, which covers both NIC associations and scale sets that
            # attach to the pool directly.
            # remove_intermediate stays False throughout: create_transitive_links
            # deletes the intermediate inside its target loop, so with more than
            # one target only the first link survives. The nodes are dropped by
            # the delete_nodes steps below instead.
            #
            # First the pool takes over its NIC associations' NICs, which also
            # covers counted associations the pool lists by base name
            {
                "operation": "link_peers_via_intermediary",
                "params": {
                    "intermediary_pattern": "azurerm_network_interface_backend_address_pool_association.",
                    "source_pattern": "azurerm_lb_backend_address_pool.",
                    "target_pattern": "azurerm_network_interface.",
                    "remove_intermediary": False,
                },
            },
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "azurerm_lb.",
                    "intermediate_pattern": "azurerm_lb_backend_address_pool.",
                    "target_pattern": "",
                    "remove_intermediate": False,
                },
            },
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "azurerm_lb.",
                    "intermediate_pattern": "azurerm_network_interface_backend_address_pool_association.",
                    "target_pattern": "azurerm_network_interface.",
                    "remove_intermediate": False,
                },
            },
            # The LB and a VM both pointing at the VM's NIC: draw LB -> VM
            {
                "operation": "link_via_common_connection",
                "params": {
                    "source_pattern": "azurerm_lb.",
                    "target_pattern": "_virtual_machine.",
                    "remove_shared_connection": True,
                },
            },
            {
                "operation": "delete_nodes",
                "params": {"resource_pattern": "azurerm_lb_probe."},
            },
            {
                "operation": "delete_nodes",
                "params": {"resource_pattern": "azurerm_lb_rule."},
            },
            {
                "operation": "delete_nodes",
                "params": {"resource_pattern": "azurerm_lb_backend_address_pool."},
            },
            {
                "operation": "delete_nodes",
                "params": {
                    "resource_pattern": "azurerm_network_interface_backend_address_pool_association."
                },
            },
        ],
    },
    "azurerm_application_gateway": {
        "description": "Pure Config-Driven: Draw an application gateway straight to the backend VMs whose NICs it points at",
        "transformations": [
            {
                "operation": "link_via_common_connection",
                "params": {
                    "source_pattern": "azurerm_application_gateway.",
                    "target_pattern": "_virtual_machine.",
                    "remove_shared_connection": True,
                },
            },
        ],
    },
    # A VPN connection resource is the link between the Azure gateway and the
    # remote peer, not a thing in its own right. Left as a node it draws twice
    # (once each way) and buries the gateway in lines.
    "azurerm_virtual_network_gateway": {
        "description": "Pure Config-Driven: Collapse VPN connections into a direct gateway to peer link",
        "transformations": [
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "azurerm_virtual_network_gateway.",
                    "intermediate_pattern": "azurerm_virtual_network_gateway_connection.",
                    "target_pattern": "azurerm_local_network_gateway.",
                    "remove_intermediate": False,
                },
            },
            {
                "operation": "delete_nodes",
                "params": {
                    "resource_pattern": "azurerm_virtual_network_gateway_connection."
                },
            },
        ],
    },
    # A local network gateway is Azure's stand-in for the far end of a VPN
    # tunnel, not a device in the subscription, so it belongs in the
    # on-premises box rather than loose on the canvas
    # A local network gateway is Azure's record of the device at the far
    # end of a VPN tunnel, so it is drawn in the on-premises box that
    # AZURE_AUTO_ANNOTATIONS links the VPN gateway to, reached by that one
    # arrow; AZURE_BIDIRECTIONAL_NODES draws the tunnel two-way
    "azurerm_local_network_gateway": {
        "description": "Pure Config-Driven: Draw VPN peers inside the on-premises box, reached through one arrow",
        "transformations": [
            {
                "operation": "move_into_group",
                "params": {
                    "resource_pattern": "azurerm_local_network_gateway.",
                    "group_name": "tv_azure_onprem.corporate_datacenter",
                    "detach_incoming": True,
                },
            },
        ],
    },
    # Route tables: the association resource is pure plumbing, but it is the
    # only thing linking a subnet to its route table - so collapse rather than
    # hide, keeping subnet -> route table
    "azurerm_route_table": {
        "description": "Pure Config-Driven: Collapse subnet to association to route table into a direct subnet to route table link",
        "transformations": [
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "azurerm_subnet.",
                    "intermediate_pattern": "azurerm_subnet_route_table_association.",
                    "target_pattern": "azurerm_route_table.",
                    "remove_intermediate": True,
                },
            },
            # Several subnets usually share one route table. A node can only be
            # drawn inside one cluster, so the sharing subnets would be left
            # with no member of their own and drift outside their VNET - give
            # each its own copy instead.
            {
                "operation": "expand_shared_children",
                "params": {
                    "parent_pattern": "azurerm_subnet.",
                    "child_pattern": "azurerm_route_table.",
                },
            },
        ],
    },
    # Grants become dashed, labelled arrows (AZURE_PERMISSION_LINKS)
    "azurerm_role_assignment": {
        "description": "Pure Config-Driven: Draw role assignments as dashed, labelled arrows from the identity to its scope",
        "transformations": [
            {"operation": "draw_grants", "params": {"grants": AZURE_PERMISSION_LINKS}},
        ],
    },
    "azuread_": {
        "description": "Pure Config-Driven: Turn Entra ID grants into arrows, then box Entra ID objects in a Microsoft Entra ID container",
        "transformations": [
            {"operation": "draw_grants", "params": {"grants": AZURE_PERMISSION_LINKS}},
            {
                # Users, groups, apps and policies live in the tenant's
                # directory, not in a resource group
                "operation": "move_into_group",
                "params": {
                    "resource_pattern": "azuread_",
                    "group_name": "tv_azure_entra.tenant",
                    "skip_hidden": True,
                },
            },
        ],
    },
    # Runs last: sweeps up services that belong to no network boundary so they
    # stop floating loose around the diagram
    "azurerm_": {
        "description": "Pure Config-Driven: Draw each VM in the subnet of its network interface and each zonal copy in its zone, and group shared services into a single Shared Services box",
        "numbered_transformations": [
            # A VM names its network interfaces, not its subnet. One with an
            # interface in each of several subnets (a firewall) goes in the
            # virtual network holding them, as these are drawn by hand
            {
                "operation": "place_by_reference",
                "params": {
                    "child_patterns": [
                        "azurerm_virtual_machine.",
                        "azurerm_linux_virtual_machine.",
                        "azurerm_windows_virtual_machine.",
                        # Renamed by AZURE_NODE_VARIANTS
                        "azurerm_virtual_machine_appliance.",
                    ],
                    "attribute": "network_interface_ids",
                    "parent_type": "azurerm_subnet",
                    "beside_type": "azurerm_network_interface",
                    "shared_parent_type": "azurerm_virtual_network",
                },
            },
        ]
        # Each numbered VM, scale set or node pool instance in the box of its
        # availability zone, one box per zone in each subnet (issue #344)
        + [
            {
                "operation": "insert_intermediate_node",
                "params": {
                    "parent_pattern": "azurerm_subnet.",
                    "child_pattern": child_pattern,
                    "intermediate_node_generator": "generate_azure_zone_node_name",
                    "one_per_parent": True,
                    "plan_metadata_keys": ["zone"],
                },
            }
            for child_pattern in ("virtual_machine", "cluster_node_pool")
        ],
        "transformations": [
            # An agent platform reads as one system: a project points at what
            # it uses, an account at its projects and models, and a
            # connection is drawn as the arrow it stands for. A connection to
            # something outside this code keeps its icon.
            {
                "operation": "point_along_references",
                "params": {
                    "resource_patterns": [
                        *AZURE_AI_PLATFORM_TYPES,
                        "azurerm_container_app",
                    ],
                    "parent_attributes": [
                        "cognitive_account_id",
                        "cognitive_account_project_id",
                        "ai_services_hub_id",
                        "container_app_environment_id",
                    ],
                },
            },
            {
                "operation": "create_transitive_links",
                "params": {
                    "source_pattern": "azurerm_cognitive_account",
                    "intermediate_pattern": "_connection_",
                    "target_pattern": "azurerm_",
                },
            },
            # Models, filters and projects name only their account, so they are
            # put in its resource group: the platform's box then fits inside
            *[
                {
                    "operation": "place_by_reference",
                    "params": {
                        "child_patterns": child_patterns,
                        "attribute": attribute,
                        "parent_type": "azurerm_resource_group",
                        "beside_type": beside_type,
                    },
                }
                for child_patterns, attribute, beside_type in (
                    (
                        ["azurerm_cognitive_deployment", "azurerm_cognitive_account_"],
                        "cognitive_account_id",
                        "azurerm_cognitive_account",
                    ),
                    (
                        ["azurerm_cognitive_account_project_connection_"],
                        "cognitive_account_project_id",
                        "azurerm_cognitive_account_project",
                    ),
                    (
                        ["azurerm_ai_foundry_project"],
                        "ai_services_hub_id",
                        "azurerm_ai_foundry",
                    ),
                )
            ],
            {
                "operation": "group_shared_services",
                "params": {
                    "service_patterns": AZURE_AI_PLATFORM_TYPES,
                    "group_name": "azurerm_group.azure_ai_foundry",
                    "always_include": "",
                    "skip_contained": False,
                    "minimum": 2,
                    # Not for a speech or vision account on its own
                    "only_with": [
                        "azurerm_ai_foundry",
                        "azurerm_cognitive_account_project",
                        "azurerm_cognitive_deployment",
                    ],
                },
            },
            {
                "operation": "group_shared_services",
                "params": {
                    "service_patterns": [
                        "azurerm_key_vault",
                        "azurerm_monitor",
                        "azurerm_log_analytics_workspace",
                        "azurerm_container_registry",
                        "azurerm_storage_account",
                        "azurerm_storage_share",
                        "azurerm_disk_encryption_set",
                    ],
                    "group_name": "azurerm_group.shared_services",
                    # No AWS IAM node on an Azure diagram
                    "always_include": "",
                },
            },
        ],
    },
}
