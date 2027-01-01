"""Azure resource-specific handlers for Terraform graph processing.

Handles special cases for Azure resources including resource groups, virtual networks,
network security groups, load balancers, and other Azure-specific relationships.
"""

from typing import Dict, List, Any, Optional
import modules.config.cloud_config_azure as cloud_config
import modules.helpers as helpers
import modules.resource_transformers as transformers
from ast import literal_eval
import re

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


# A reference to a resource inside an attribute: azurerm_key_vault.kv in
# "${azurerm_key_vault.kv.id}", with any module.<name>. prefix it carries
_REFERENCE = re.compile(r"(?:module\.[\w-]+\.)*(?:azurerm|azuread)_\w+\.[\w-]+")


def _source_value(node: str, attribute: str, tfdata: Dict[str, Any]) -> str:
    """An attribute as the Terraform source writes it.

    The plan often knows a role assignment's principal_id and scope only
    after apply, but the source still says which resources they come from:
    principal_id = azurerm_user_assigned_identity.app.principal_id.
    """
    base = helpers.get_no_module_name(node).split("~")[0]
    resource_type, _, name = base.partition(".")
    name = name.split("[")[0]
    for blocks in tfdata.get("all_resource", {}).values():
        for block in blocks:
            body = (
                block.get(resource_type, {}).get(name)
                if isinstance(block, dict)
                else None
            )
            if isinstance(body, dict):
                return str(body.get(attribute, ""))
    return ""


def _referenced_nodes(node: str, attribute: str, tfdata: Dict[str, Any]) -> List[str]:
    """Graph nodes that one of node's attributes refers to."""
    text = " ".join(
        (
            transformers.attribute_text(node, attribute, tfdata),
            _source_value(node, attribute, tfdata),
        )
    )
    references = set(_REFERENCE.findall(text))
    found = []
    for candidate in tfdata["graphdict"]:
        base = helpers.without_own_index(candidate)
        if candidate != node and any(
            base == ref or base.endswith("." + ref) for ref in references
        ):
            found.append(candidate)
    return found


def _type_of(node: str) -> str:
    return helpers.get_no_module_name(node).split(".")[0]


def _grant_label(grant: str, link: Dict[str, Any], tfdata: Dict[str, Any]) -> str:
    """What a grant allows: its role's name, or the link's fixed label."""
    label = transformers.attribute_value(grant, link.get("label_attribute", ""), tfdata)
    if not label and link.get("label_reference"):
        # A custom role: name it after its azurerm_role_definition
        roles = _referenced_nodes(grant, link["label_reference"], tfdata)
        label = transformers.attribute_value(roles[0], "name", tfdata) if roles else ""
    return label or link.get("label", "")


def _add_permission_link(
    tfdata: Dict[str, Any], source: str, target: str, label: str
) -> None:
    """Draw source -> target as a permission, with its label."""
    links = tfdata["graphdict"][source]
    if target not in links:
        links.append(target)
    meta = tfdata["meta_data"].setdefault(source, {})
    if target not in meta.setdefault("permission_edges", []):
        meta["permission_edges"].append(target)
    if label:
        meta.setdefault("edge_labels", []).append({target: label})


def azure_handle_permission_links(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Draw each grant (AZURE_PERMISSION_LINKS) as a dashed, labelled arrow.

    A role assignment says that a principal (a managed identity, a service
    principal, a group, or a resource's own system-assigned identity) may use
    a scope with a role. Drawn as a node its GUID name is noise, so instead:

        azurerm_role_assignment.read_secrets
            principal_id         = azurerm_user_assigned_identity.app.principal_id
            scope                = azurerm_key_vault.secrets.id
            role_definition_name = "Key Vault Secrets User"

    becomes the arrow azurerm_user_assigned_identity.app ->
    azurerm_key_vault.secrets labelled "Key Vault Secrets User". The arrow is
    recorded in the origin's meta_data["permission_edges"], which drawing.py
    reads to draw it dashed and to let it into the Shared Services box. The
    grant itself is then removed from the graph.

    Why not config-driven: grant ends are references resolved from both the
    plan and the HCL source (including a resource's system-assigned identity)
    and recorded as permission_edges and edge_labels for drawing; no
    transformer reads all_resource or writes edge metadata, so this stays a
    function driven by the AZURE_PERMISSION_LINKS table.
    """

    def ends(grant: str, attribute: str) -> List[str]:
        """What a grant's attribute refers to; a box cannot be an arrow's end."""
        nodes = _referenced_nodes(grant, attribute, tfdata)
        return [n for n in nodes if not helpers.is_group(n)]

    for link in cloud_config.AZURE_PERMISSION_LINKS:
        grants = [
            n for n in tfdata["graphdict"] if _type_of(n) == link["resource_type"]
        ]
        for grant in grants:
            label = _grant_label(grant, link, tfdata)
            targets = ends(grant, link["to_attribute"])
            for source in ends(grant, link["from_attribute"]):
                for target in targets:
                    _add_permission_link(tfdata, source, target, label)
            helpers.delete_node(tfdata, grant)
    return tfdata
