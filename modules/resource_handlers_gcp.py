"""GCP resource-specific handlers for Terraform graph processing.

Handles special cases for GCP resources including projects, VPCs, subnets,
firewall rules, load balancers, and other GCP-specific relationships.
"""

from typing import Dict, List, Any
import modules.config.cloud_config_gcp as cloud_config
import modules.helpers as helpers
from ast import literal_eval
import re
import copy

REVERSE_ARROW_LIST = cloud_config.GCP_REVERSE_ARROW_LIST
IMPLIED_CONNECTIONS = cloud_config.GCP_IMPLIED_CONNECTIONS
GROUP_NODES = cloud_config.GCP_GROUP_NODES
CONSOLIDATED_NODES = cloud_config.GCP_CONSOLIDATED_NODES
NODE_VARIANTS = cloud_config.GCP_NODE_VARIANTS
SPECIAL_RESOURCES = cloud_config.GCP_SPECIAL_RESOURCES
SHARED_SERVICES = cloud_config.GCP_SHARED_SERVICES
DISCONNECT_SERVICES = cloud_config.GCP_DISCONNECT_LIST


def handle_special_cases(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle special resource cases and disconnections for GCP.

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


def match_resources(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Match GCP resources based on patterns and dependencies.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with resources matched
    """
    # TODO: Implement GCP-specific resource matching in Phase 4 (US2)
    # - Match firewall rules to VPCs
    # - Match instances to subnets
    # - Match load balancers to backend services
    return tfdata


def generate_region_node_name(subnet_name: str, subnet_metadata: Dict[str, Any]) -> str:
    """Generate region node name from subnet metadata.

    This is a helper function for the insert_intermediate_node transformer.
    GCP subnets are regional resources, so they have a region attribute.

    Args:
        subnet_name: Name of the subnet resource (unused - required for transformer signature)
        subnet_metadata: Metadata dictionary for the subnet

    Returns:
        Generated region node name (e.g., "tv_gcp_region.us-central1")
    """
    _ = subnet_name  # Unused but required by transformer signature

    # GKE clusters and some other resources give "location" for "region"
    region = (
        subnet_metadata.get("region")
        or subnet_metadata.get("location")
        or "unknown-region"
    )

    # Use tv_gcp_region prefix (synthetic TerraVision node, not real Terraform resource)
    # Similar to existing: tv_gcp_users, tv_gcp_onprem, tv_azurerm_zone, aws_az
    region_node = f"tv_gcp_region.{region}"
    region_node = region_node.replace("-", "_")

    return region_node


def generate_zone_node_name(
    instance_name: str, instance_metadata: Dict[str, Any]
) -> str:
    """Generate zone node name from instance metadata.

    This is a helper function for the insert_intermediate_node transformer.
    GCP instances run in specific zones (e.g., us-central1-a).

    Args:
        instance_name: Name of the instance resource (unused - required for transformer signature)
        instance_metadata: Metadata dictionary for the instance

    Returns:
        Generated zone node name (e.g., "tv_gcp_zone.us_central1_a")
    """
    _ = instance_name  # Unused but required by transformer signature

    zone = instance_metadata.get("zone", "unknown-zone")

    # Use tv_gcp_zone prefix (synthetic TerraVision node, not real Terraform resource)
    zone_node = f"tv_gcp_zone.{zone}"
    zone_node = zone_node.replace("-", "_")

    return zone_node


def _has_type(node: str, prefix: str) -> bool:
    return helpers.get_no_module_name(node).startswith(prefix)


def _subnet_of_each_template(tfdata: Dict[str, Any]) -> Dict[str, str]:
    """The subnet each instance template's network interface is in.

    Read from original_graphdict, the Terraform graph before any change:
    handlers run in an order that depends on the resources in the plan, and
    another may have moved a template already.
    """
    return {
        template: subnet
        for subnet, links in tfdata.get(
            "original_graphdict", tfdata["graphdict"]
        ).items()
        if _has_type(subnet, "google_compute_subnetwork")
        for template in links
        if _has_type(template, "google_compute_instance_template")
    }


def _zone_box_in_subnet(tfdata: Dict[str, Any], subnet: str, zone: str) -> str:
    """The box for a zone inside one subnet, created if it has none yet.

    Several subnets can have resources in the same zone. A box is drawn in
    one parent only, so each subnet gets its own copy (zone, zone~2).
    """
    graph = tfdata["graphdict"]
    base = f"tv_gcp_zone.{zone}".replace("-", "_")
    for child in graph[subnet]:
        if child.startswith(base):
            return child
    existing = sum(node.startswith(base) for node in graph)
    box = f"{base}~{existing + 1}" if existing else base
    graph[box] = []
    tfdata["meta_data"].setdefault(box, {"zone": zone})
    graph[subnet].append(box)
    return box


def _add_group_instances(
    tfdata: Dict[str, Any], igm: str, zone_box: str, template: str
) -> None:
    """Draw the target_size instances a group manager runs, in its zone."""
    graph = tfdata["graphdict"]
    plan = tfdata.get("original_metadata", {}).get(igm, {})
    try:
        size = int(plan.get("target_size") or 0)
    except (ValueError, TypeError):
        return
    for i in range(1, size + 1):
        instance = (
            f"google_compute_instance.{plan.get('base_instance_name', 'instance')}~{i}"
        )
        graph.setdefault(instance, [])
        tfdata["meta_data"].setdefault(
            instance,
            {
                "zone": plan.get("zone", "unknown-zone"),
                "synthetic": True,
                "instance_template": template,
            },
        )
        # In the zone's box, with an arrow from the group that manages it
        for node in (zone_box, igm):
            if instance not in graph[node]:
                graph[node].append(instance)


def _delete_zones_outside_subnets(tfdata: Dict[str, Any]) -> None:
    """Remove zone boxes no subnet holds, left when a group was moved."""
    graph = tfdata["graphdict"]
    held = {
        child
        for node, children in graph.items()
        if _has_type(node, "google_compute_subnetwork")
        for child in children
    }
    for node in list(graph):
        if node.startswith("tv_gcp_zone.") and node not in held:
            helpers.delete_node(tfdata, node, delete_meta_data=True)


def gcp_link_igms_to_subnet_zones(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Link instance group managers to zones and create synthetic VM instances.

    IGMs are zonal resources that should be organized:
    Subnet → Zone → IGM → Synthetic VMs (based on target_size)

    Each group's template says which subnet it is in. The group and its
    instances are drawn in a box for its zone inside that subnet.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with IGMs linked to subnet zones and populated with synthetic VMs

    Why not config-driven: each IGM is placed in a zone box per subnet found by
    following its instance template to the subnet, and target_size synthetic
    instances are created under it; no transformer follows a two-step reference
    or creates nodes from a size attribute.
    """
    # One run handles every group, and it is called once per matching type
    if tfdata.get("_gcp_igm_zones_processed"):
        return tfdata
    tfdata["_gcp_igm_zones_processed"] = True

    graph = tfdata["graphdict"]
    subnet_of = _subnet_of_each_template(tfdata)
    hidden = tfdata.get("hidden", [])
    # Zonal groups only: a regional one's type has another prefix
    groups = [
        node
        for node in graph
        if _has_type(node, "google_compute_instance_group_manager")
        and node not in hidden
    ]
    for igm in groups:
        # IGM → template, after arrow reversal
        template = next(
            (n for n in graph[igm] if _has_type(n, "google_compute_instance_template")),
            None,
        )
        subnet = subnet_of.get(template)
        # A zone box needs a subnet to be drawn in (FR-008a)
        if not template or subnet not in graph:
            continue
        zone = tfdata.get("original_metadata", {}).get(igm, {}).get("zone")
        zone_box = _zone_box_in_subnet(tfdata, subnet, zone or "unknown-zone")
        if igm not in graph[zone_box]:
            graph[zone_box].append(igm)
        _add_group_instances(tfdata, igm, zone_box, template)

    _delete_zones_outside_subnets(tfdata)
    return tfdata
