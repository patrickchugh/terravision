"""Azure resource-specific handlers for Terraform graph processing.

Handles special cases for Azure resources including resource groups, virtual networks,
network security groups, load balancers, and other Azure-specific relationships.
"""

from typing import Dict, List, Any, Optional
import modules.config.cloud_config_azure as cloud_config
import modules.helpers as helpers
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


def azure_handle_vnet(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle Azure Virtual Network relationships.

    VNets are network boundary containers within Resource Groups.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with VNet relationships configured

    Why not config-driven: subnets are linked to their VNet by
    virtual_network_name, which may be a literal name with no graph edge, and
    the VNet becomes the subnet's only container; no transformer matches a
    child attribute against each parent's deployed name.
    """
    # Find all VNets
    vnets = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], "azurerm_virtual_network"
    )

    if not vnets:
        return tfdata

    # Find all subnets and link them to their VNets
    subnets = helpers.list_of_dictkeys_containing(tfdata["graphdict"], "azurerm_subnet")

    for vnet in vnets:
        vnet_name = helpers.get_no_module_name(vnet).split(".")[-1]

        for subnet in subnets:
            # Skip subnet associations
            if "association" in subnet:
                continue

            # Check if subnet references this VNet
            if tfdata["meta_data"].get(subnet):
                vnet_ref = tfdata["meta_data"][subnet].get("virtual_network_name", "")
                if _node_matches(vnet, vnet_ref, tfdata):
                    if subnet not in tfdata["graphdict"].get(vnet, []):
                        tfdata["graphdict"][vnet].append(subnet)
                    # Remove subnet from other parents that aren't VNets
                    parent_list = helpers.list_of_parents(tfdata["graphdict"], subnet)
                    for parent in parent_list:
                        parent_type = helpers.get_no_module_name(parent).split(".")[0]
                        if parent != vnet and parent_type != "azurerm_virtual_network":
                            if subnet in tfdata["graphdict"].get(parent, []):
                                helpers.safe_remove_connection(tfdata, parent, subnet)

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
    # Place VMs into subnets (runs after numbering to handle numbered VMs correctly)
    tfdata = place_vms_in_subnets(tfdata)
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


def _search_text(node: str, key: str, tfdata: Dict[str, Any]) -> str:
    """Both views of an attribute joined into one searchable haystack.

    meta_data holds what the HCL says (``${azurerm_network_interface.x.id}``)
    while original_metadata holds what the plan resolved (a full ARM id). Which
    one is present depends on how the plan was produced, so search both.
    Use _value() when you need the attribute itself rather than a haystack.
    """
    views = (
        _metadata_of(node, tfdata, "meta_data").get(key, ""),
        _metadata_of(node, tfdata, "original_metadata").get(key, ""),
    )
    return " ".join(str(v) for v in views if v)


def _metadata_of(node: str, tfdata: Dict[str, Any], view: str) -> Dict[str, Any]:
    """Metadata for a node, tolerating a type rename by handle_variants().

    Variant renames (a Palo Alto VM becoming an appliance node) change the
    graphdict key but leave metadata under the original key, so fall back to
    matching on the resource name alone.
    """
    metadata = tfdata.get(view, {})
    if node in metadata:
        return metadata[node]
    name_part = node.split(".", 1)[-1]
    for key, value in metadata.items():
        if key.split(".", 1)[-1] == name_part:
            return value
    return {}


def _node_matches(node: str, reference: str, tfdata: Dict[str, Any]) -> bool:
    """True when *reference* points at *node*.

    A reference is either an HCL expression or a resolved ARM id, and neither
    ever carries the ``~N`` suffix terravision appends to count instances. So a
    plain substring test against the graph key silently fails for every
    counted resource:

        node in graph :  azurerm_network_interface.fw01-eth1-0[0]~1
        reference     :  ${azurerm_network_interface.fw01-eth1-0[0].id}

    That is why only the one NIC without a count ever got its NSG badge. The
    suffix is stripped here so every caller matches consistently; the deployed
    Azure name is tried last, for references that resolved to an ARM id.
    """
    if not reference:
        return False
    reference = str(reference)
    base = node.split("~")[0]
    if base in reference:
        return True
    if base.split(".", 1)[-1] in reference:
        return True
    azure_name = _value(node, "name", tfdata)
    return bool(azure_name) and azure_name in reference


def _value(node: str, key: str, tfdata: Dict[str, Any]) -> str:
    """A single attribute value, preferring the plan-resolved one."""
    for view in ("original_metadata", "meta_data"):
        value = _metadata_of(node, tfdata, view).get(key)
        if value and isinstance(value, str):
            return value
    return ""


def _vnet_containing(subnets: List[str], tfdata: Dict[str, Any]) -> Optional[str]:
    """Return the VNET that holds the most of the given subnets, if any."""
    vnets = [
        v
        for v in helpers.list_of_dictkeys_containing(
            tfdata["graphdict"], "azurerm_virtual_network."
        )
        if "peering" not in v and "gateway" not in v
    ]
    best, best_score = None, 0
    for vnet in vnets:
        score = sum(1 for s in subnets if s in tfdata["graphdict"].get(vnet, []))
        if score > best_score:
            best, best_score = vnet, score
    return best


def place_vms_in_subnets(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Place VMs into subnets based on their NIC placements.

    This function runs AFTER create_multiple_resources so numbered VMs exist.
    It places VMs in the same subnet as their NICs for proper visual hierarchy.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with VMs placed in subnets
    """
    # Find all subnets
    subnets = [
        s
        for s in helpers.list_of_dictkeys_containing(
            tfdata["graphdict"], "azurerm_subnet"
        )
        if "association" not in s
    ]

    # Find all VMs (numbered and unnumbered)
    vms = []
    for vm_type in [
        "azurerm_virtual_machine",
        "azurerm_linux_virtual_machine",
        "azurerm_windows_virtual_machine",
        "azurerm_virtual_machine_appliance",  # renamed by handle_variants()
    ]:
        vms.extend(helpers.list_of_dictkeys_containing(tfdata["graphdict"], vm_type))

    # Find all NICs
    nics = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], "azurerm_network_interface"
    )
    nics = [n for n in nics if "association" not in n]

    # Work out which subnets hold each VM's NICs before placing anything. A
    # diagram nests strictly, so a VM can only live in one box.
    vm_subnets: Dict[str, List[str]] = {}
    for subnet in subnets:
        for nic in tfdata["graphdict"].get(subnet, []):
            if "azurerm_network_interface" not in nic:
                continue
            for vm in vms:
                vm_nic_ids = _search_text(vm, "network_interface_ids", tfdata)
                if _node_matches(nic, vm_nic_ids, tfdata):
                    if subnet not in vm_subnets.setdefault(vm, []):
                        vm_subnets[vm].append(subnet)

    for vm, owning_subnets in vm_subnets.items():
        if len(owning_subnets) == 1:
            # Single-homed: the VM belongs in its NIC's subnet
            subnet = owning_subnets[0]
            if vm not in tfdata["graphdict"].get(subnet, []):
                tfdata["graphdict"][subnet].append(vm)
            continue

        # Multi-homed (a firewall or other appliance with a NIC in each of the
        # external, internal and management subnets). No single subnet is
        # correct, so the VM goes up to the VNET holding them and keeps its
        # NICs where they are - which is how these are drawn by hand.
        parent_vnet = _vnet_containing(owning_subnets, tfdata)
        if parent_vnet and vm not in tfdata["graphdict"].get(parent_vnet, []):
            tfdata["graphdict"][parent_vnet].append(vm)

    # Clean up base NIC nodes that were numbered - remove them from subnets
    # This handles the case where the base NIC was added to subnet before numbering occurred
    for subnet in subnets:
        subnet_children = tfdata["graphdict"].get(subnet, [])[:]
        for child in subnet_children:
            if (
                "azurerm_network_interface" in child
                and "~" not in child
                and "association" not in child
            ):
                # Check if this base NIC has numbered instances
                # Handle both formats: base~1 and base[0]~1 (from count)
                child_prefix = child.rsplit(".", 1)[0]  # Get resource type prefix
                child_name = (
                    child.rsplit(".", 1)[1] if "." in child else ""
                )  # Get resource name

                numbered_versions = [
                    k
                    for k in tfdata["graphdict"].keys()
                    if "~" in k and child_name in k and "azurerm_network_interface" in k
                ]
                # If numbered versions exist, remove the base node reference
                if numbered_versions:
                    helpers.safe_remove_connection(tfdata, subnet, child)

    return tfdata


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
        (_search_text(node, attribute, tfdata), _source_value(node, attribute, tfdata))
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
    graphdict = tfdata["graphdict"]
    for link in cloud_config.AZURE_PERMISSION_LINKS:
        grants = [n for n in list(graphdict) if _type_of(n) == link["resource_type"]]
        for grant in grants:
            label = _value(grant, link.get("label_attribute", ""), tfdata)
            if not label and link.get("label_reference"):
                # A custom role: name it after its azurerm_role_definition
                roles = _referenced_nodes(grant, link["label_reference"], tfdata)
                label = _value(roles[0], "name", tfdata) if roles else ""
            label = label or link.get("label", "")
            # Boxes (a resource group, a VMSS) cannot be an arrow's end
            sources = [
                n
                for n in _referenced_nodes(grant, link["from_attribute"], tfdata)
                if _type_of(n) not in GROUP_NODES
            ]
            targets = [
                n
                for n in _referenced_nodes(grant, link["to_attribute"], tfdata)
                if _type_of(n) not in GROUP_NODES
            ]
            for source in sources:
                meta = tfdata["meta_data"].setdefault(source, {})
                for target in targets:
                    if target not in graphdict[source]:
                        graphdict[source].append(target)
                    if target not in meta.setdefault("permission_edges", []):
                        meta["permission_edges"].append(target)
                    if label:
                        meta.setdefault("edge_labels", []).append({target: label})
            helpers.delete_node(tfdata, grant)
    return tfdata
