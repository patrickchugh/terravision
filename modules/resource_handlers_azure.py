"""Azure resource-specific handlers for Terraform graph processing.

Handles special cases for Azure resources including resource groups, virtual networks,
network security groups, load balancers, and other Azure-specific relationships.
"""

from typing import Any, Dict, Optional
import modules.config.cloud_config_azure as cloud_config
import modules.helpers as helpers
from ast import literal_eval

REVERSE_ARROW_LIST = cloud_config.AZURE_REVERSE_ARROW_LIST
IMPLIED_CONNECTIONS = cloud_config.AZURE_IMPLIED_CONNECTIONS
GROUP_NODES = cloud_config.AZURE_GROUP_NODES
CONSOLIDATED_NODES = cloud_config.AZURE_CONSOLIDATED_NODES
NODE_VARIANTS = cloud_config.AZURE_NODE_VARIANTS
SPECIAL_RESOURCES = cloud_config.AZURE_SPECIAL_RESOURCES
SHARED_SERVICES = cloud_config.AZURE_SHARED_SERVICES
DISCONNECT_SERVICES = cloud_config.AZURE_DISCONNECT_LIST


def handle_special_cases(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle special resource cases and disconnections for Azure.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with special cases handled
    """
    # Remove connections to services specified in disconnect services
    for r in sorted(tfdata["graphdict"].keys()):
        for d in DISCONNECT_SERVICES:
            if d in r:
                tfdata["graphdict"][r] = []
    return tfdata


def _type_of(node: str) -> str:
    return helpers.get_no_module_name(node).split(".")[0]


def azure_handle_nsg(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Record each NSG as a badge on the subnet or NIC it protects.

    The config's transformers have already drawn subnet -> NSG and
    NSG -> NIC from the association resources and deleted them. This marks
    those pairs so the renderer draws the NSG as a shield in the subnet's
    corner or on the NIC icon.

    Why not config-driven: badges are a drawing hint (tfdata["badges"]),
    and no transformer records drawing hints.
    """
    graph = tfdata["graphdict"]
    for node, links in graph.items():
        kind = _type_of(node)
        for target in links:
            target_kind = _type_of(target)
            if (
                kind == "azurerm_subnet"
                and target_kind == "azurerm_network_security_group"
            ):
                tfdata.setdefault("badges", {})[node] = target
            elif (
                kind == "azurerm_network_security_group"
                and target_kind == "azurerm_network_interface"
            ):
                tfdata.setdefault("badges", {})[target] = node
    return tfdata


# azure_handle_sharedgroup REMOVED - Decision 9: Shared services grouping
# is now core functionality in graphmaker.py (group_shared_services_core)
# instead of a handler. This eliminates per-provider duplication.


def match_resources(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Match Azure resources based on patterns and dependencies.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with resources matched
    """
    return tfdata


def generate_azure_zone_node_name(
    instance_name: str, instance_metadata: Dict[str, Any]
) -> Optional[str]:
    """Zone box for a numbered VM, scale set or node pool instance.

    A helper for the insert_intermediate_node transformer. A VM names its one
    ``zone``; scale sets and node pools list their ``zones``, and each
    numbered copy stands for one of them.

    Returns:
        A name such as "tv_azurerm_zone.zone_1", or None when the instance is
        not zonal or its zone is only known after apply.
    """
    number = instance_name.rpartition("~")[2]
    if "~" not in instance_name or not number.isdigit():
        return None
    zone = instance_metadata.get("zone")
    zones = instance_metadata.get("zones")
    if isinstance(zones, str):
        try:
            zones = literal_eval(zones)
        except (ValueError, SyntaxError):
            zones = None
    if isinstance(zones, list) and 0 < int(number) <= len(zones):
        zone = zones[int(number) - 1]
    # Azure zones are numbers; anything else is an unresolved expression
    zone = str(zone).strip("\"'")
    return f"tv_azurerm_zone.zone_{zone}" if zone.isdigit() else None
