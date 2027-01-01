"""Azure resource handler configurations.

Defines transformation pipelines for Azure resources.
Patterns support wildcards via substring matching.
"""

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
    # Grants become dashed, labelled arrows (AZURE_PERMISSION_LINKS). Pure
    # Function: the principal and scope are references to resolve from the
    # source as well as the plan, which no transformer does.
    "azurerm_role_assignment": {
        "description": "Pure Function: Draw role assignments as dashed, labelled arrows from the identity to its scope",
        "additional_handler_function": "azure_handle_permission_links",
    },
    "azuread_": {
        "description": "Hybrid: Turn Entra ID grants into arrows, then box Entra ID objects in a Microsoft Entra ID container",
        "handler_execution_order": "before",
        "additional_handler_function": "azure_handle_permission_links",
        "transformations": [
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
