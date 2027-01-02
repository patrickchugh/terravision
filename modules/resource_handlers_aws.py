"""AWS resource-specific handlers for Terraform graph processing.

Handles special cases for AWS resources including security groups, load balancers,
EFS, CloudFront, autoscaling, subnets, and other AWS-specific relationships.
"""

from typing import Any, Dict, Iterable, List
import modules.config.cloud_config_aws as cloud_config
import modules.helpers as helpers
import modules.resource_transformers as transformers
from ast import literal_eval
import re
import copy

REVERSE_ARROW_LIST = cloud_config.AWS_REVERSE_ARROW_LIST
IMPLIED_CONNECTIONS = cloud_config.AWS_IMPLIED_CONNECTIONS
GROUP_NODES = cloud_config.AWS_GROUP_NODES
CONSOLIDATED_NODES = cloud_config.AWS_CONSOLIDATED_NODES
NODE_VARIANTS = cloud_config.AWS_NODE_VARIANTS
SPECIAL_RESOURCES = cloud_config.AWS_SPECIAL_RESOURCES
SHARED_SERVICES = cloud_config.AWS_SHARED_SERVICES
EDGE_NODES = cloud_config.AWS_EDGE_NODES
DISCONNECT_SERVICES = cloud_config.AWS_DISCONNECT_LIST


def handle_special_cases(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle special resource cases and disconnections.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with special cases handled
    """
    # Handle cases where resources have transitive link via sqs policy
    tfdata["graphdict"] = link_sqs_queue_policy(tfdata["graphdict"])

    # Remove connections to services specified in disconnect services
    for r in sorted(tfdata["graphdict"].keys()):
        for d in DISCONNECT_SERVICES:
            if d in r:
                tfdata["graphdict"][r] = []

    return tfdata


def _type_of(node: str) -> str:
    """A node's resource type, without its module path."""
    return helpers.get_no_module_name(node).split(".")[0]


def _nodes_of_type(nodes: Iterable[str], *types: str) -> List[str]:
    return [n for n in nodes if _type_of(n) in types]


def _all_metadata_nodes(tfdata: Dict[str, Any]) -> List[str]:
    """Every node with metadata in either view, drawn or not."""
    views = (tfdata.get("meta_data", {}), tfdata.get("original_metadata", {}))
    return list(dict.fromkeys(node for view in views for node in view))


def _both_views(tfdata: Dict[str, Any], node: str) -> Dict[str, Any]:
    """A node's plan attributes, overlaid with what its source says."""
    return {
        **tfdata.get("original_metadata", {}).get(node, {}),
        **tfdata.get("meta_data", {}).get(node, {}),
    }


def _plan_value(tfdata: Dict[str, Any], node: str, key: str) -> Any:
    """An attribute from the plan, or from the source when the plan has none.

    Variable resolution sometimes nulls attributes (a ``local`` that cannot
    be evaluated); the plan keeps the real value, such as a subnet's id.
    """
    value = (tfdata.get("original_metadata", {}).get(node) or {}).get(key)
    if value in (None, "", []):
        value = (tfdata.get("meta_data", {}).get(node) or {}).get(key)
    return value


def _known_value(tfdata: Dict[str, Any], node: str, key: str) -> Any:
    """An attribute whose value is known before apply, or None.

    A numbered copy without metadata of its own has its original's.
    """
    for view in ("original_metadata", "meta_data"):
        source = tfdata.get(view, {})
        value = (source.get(node) or source.get(node.split("~")[0]) or {}).get(key)
        # True is a value only known after apply
        if value not in (None, "", [], True):
            return value
    return None


def _move_links(
    graph: Dict[str, List[str]], node: str, to: List[str], skip: Iterable[str] = ()
) -> None:
    """Link whatever pointed at ``node`` to each of ``to`` instead."""
    for parent, links in graph.items():
        if node in links and parent not in skip:
            links.remove(node)
            links.extend(n for n in to if n not in links)


def _split_over_subnets(tfdata: Dict[str, Any], node: str, subnets: List[str]) -> None:
    """Replace a node with a numbered copy in each subnet it spans."""
    graph = tfdata["graphdict"]
    copies = transformers.number_node(tfdata, node, len(subnets))
    for subnet, copied in zip(subnets, copies):
        helpers.safe_remove_connection(tfdata, subnet, node)
        if copied not in graph[subnet]:
            graph[subnet].append(copied)
    _move_links(graph, node, copies)
    helpers.delete_node(tfdata, node, remove_from_connections=False)


def _copy_count(tfdata: Dict[str, Any], source: str, target: str) -> None:
    """Give one node another's count, when it has one."""
    count = tfdata["meta_data"].get(source, {}).get("count")
    if count is None:
        return
    count = int(count) if isinstance(count, (int, str)) else count
    tfdata["meta_data"].setdefault(target, {})["count"] = count


def aws_handle_autoscaling(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Number an autoscaling target and its service per subnet.

    Copies the count of the subnet a scaled service sits in onto the
    autoscaling target and the service, so create_multiple_resources draws
    one copy per subnet. The config's link_via_common_connection then turns
    subnet -> service into subnet -> target.

    Why not config-driven: this writes count metadata for the numbering
    step, and no transformer writes metadata; the link change is config.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with autoscaling configured
    """
    graph = tfdata["graphdict"]
    targets = [
        r
        for r in graph
        if helpers.get_no_module_name(r).startswith("aws_appautoscaling_target")
    ]
    if not targets:
        return tfdata
    services = next(v for k, v in graph.items() if "aws_appautoscaling_target" in k)
    subnets = [
        k for k in graph if helpers.get_no_module_name(k).startswith("aws_subnet")
    ]
    for target in targets:
        if tfdata["meta_data"].get(target, {}).get("count"):
            continue
        for service in services:
            subnet = next((s for s in subnets if service in graph[s]), None)
            if subnet is None:
                continue
            _copy_count(tfdata, subnet, target)
            if "policy" not in service.lower():
                _copy_count(tfdata, subnet, service)
    return tfdata


def _add_suffix(s: str) -> str:
    """Add numeric suffix based on last character.

    Args:
        s: String to add suffix to

    Returns:
        String with numeric suffix if last char is alphabetic
    """
    if s and s[-1].isalpha():
        return s + "~" + str(ord(s[-1].lower()) - ord("a") + 1)
    return s


def generate_az_node_name(subnet_name: str, subnet_metadata: Dict[str, Any]) -> str:
    """Generate availability zone node name from subnet metadata.

    This is a helper function for the insert_intermediate_node transformer.

    Args:
        subnet_name: Name of the subnet resource, used for its copy number
        subnet_metadata: Metadata dictionary for the subnet

    Returns:
        Generated AZ node name
    """
    # Prefer availability_zone_id when available (more specific than availability_zone)
    az_value = subnet_metadata.get("availability_zone", "")
    az_id = subnet_metadata.get("availability_zone_id", "")
    region = subnet_metadata.get("region")

    # Boolean True means "computed after apply" in Terraform plan — not a real value
    _is_computed = lambda v: v is True or str(v) == "True"

    if az_id and not _is_computed(az_id):
        # Use availability_zone_id directly - it's already unique per AZ
        az = "aws_az.availability_zone_" + str(az_id)
        az = az.replace("-", "_")
        # Don't add suffix - the zone ID is already unique
    elif az_value and not _is_computed(az_value):
        # Use availability_zone value and add suffix for zone letter
        az = "aws_az.availability_zone_" + str(az_value)
        az = az.replace("-", "_")
        az = _add_suffix(az)
    else:
        # No real AZ info (both values are known only after apply). Numbered
        # copies from count or for_each are normally spread across zones by
        # their index, so each copy number gets its own zone box ("Zone 2")
        # rather than every subnet sharing one box named after the region.
        # A subnet with no index keeps the region (or "unknown") fallback.
        copy = _subnet_copy_number(subnet_name)
        if copy:
            return f"aws_az.availability_zone_{copy}~{copy}"
        if not region:
            return "aws_az.availability_zone_unknown"
        az = "aws_az.availability_zone_" + str(region)
        az = az.replace("-", "_")
        az = _add_suffix(az)

    return az


def _subnet_copy_number(subnet_name: str) -> int:
    """The 1-based copy number of a numbered subnet, or 0 when it has none.

    ``aws_subnet.private~2`` is copy 2; ``module.vpc.aws_subnet.private[1]``
    (a count index, 0-based) is also copy 2.
    """
    match = re.search(r"~(\d+)$", subnet_name or "")
    if match:
        return int(match.group(1))
    match = re.search(r"\[(\d+)\]$", subnet_name or "")
    if match:
        return int(match.group(1)) + 1
    return 0


def _make_file_systems_destinations(
    tfdata: Dict[str, Any], mount_target_type: str = "aws_efs_mount_target"
) -> None:
    """Turn a file system's own links around, except those to mount targets."""
    graph = tfdata["graphdict"]
    for fs in helpers.list_of_dictkeys_containing(graph, "aws_efs_file_system"):
        for linked in sorted(graph[fs]):
            helpers.safe_remove_connection(tfdata, fs, linked)
            if not helpers.get_no_module_name(linked).startswith(mount_target_type):
                graph.setdefault(linked, []).append(fs)


def aws_handle_efs(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Draw the path to an EFS file system through its mount targets.

    The configured bidirectional_link has already pointed the mount targets
    at the file system. This turns the file system's other links around, so
    it is only ever a destination, and sends container services to the mount
    target instead of the file system.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with EFS relationships configured

    Why not config-driven: link_via_common_connection links every service to
    every mount target, which draws arrows across zones. Naming the mount
    target without its number lets create_multiple_resources() pair each
    numbered task with the mount target in its own zone, and no transformer
    links to an unnumbered name.
    """
    graph = tfdata["graphdict"]
    mount_targets = helpers.list_of_dictkeys_containing(graph, "aws_efs_mount_target")
    if not mount_targets:
        return tfdata
    _make_file_systems_destinations(tfdata)
    mount_target = helpers.remove_brackets_and_numbers(mount_targets[0].split("~")[0])
    for node in sorted(graph):
        if not helpers.consolidated_node_check(node, tfdata):
            continue
        for linked in list(graph[node]):
            if helpers.get_no_module_name(linked).startswith("aws_efs_file_system"):
                helpers.safe_remove_connection(tfdata, node, linked)
                graph[node].append(mount_target)
    return tfdata


def handle_indirect_sg_rules(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle indirect security group associations via SG rules.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with indirect SG rules resolved
    """
    # Find all security groups
    sglist = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], "aws_security_group."
    )
    # Process each security group
    for sg in sorted(sglist):
        for sg_connection in sorted(list(tfdata["graphdict"][sg])):
            # Check if connection is a security group rule
            if helpers.get_no_module_name(sg_connection).startswith(
                "aws_security_group_rule"
            ):
                # Find the actual resource the rule connects to
                matched_resource = helpers.find_resource_containing(
                    tfdata["graphdict"].keys(), sg_connection
                )
                # Replace rule with actual resource connection
                if matched_resource and len(tfdata["graphdict"][matched_resource]) > 0:
                    helpers.safe_remove_connection(tfdata, sg, sg_connection)
                    tfdata["graphdict"][sg].append(
                        tfdata["graphdict"][matched_resource][0]
                    )
    return tfdata


def _give_node_its_own_group(tfdata: Dict[str, Any], node: str, group: str) -> None:
    """Draw a node in its own copy of a security group that holds others too."""
    graph, metadata = tfdata["graphdict"], tfdata["meta_data"]
    if "~" in node:
        graph[f"{group}~{node.split('~')[1]}"] = [node]
        return
    own = f"{group}_{node.split('.')[-1]}"
    graph[own] = [node]
    if group in metadata:
        metadata[own] = copy.deepcopy(metadata[group])
    # The copy now owns this relationship
    helpers.safe_remove_connection(tfdata, group, node)


def _bind_to_security_groups(tfdata: Dict[str, Any], node: str) -> List[str]:
    """Turn node -> security group into the group holding the node.

    Returns the groups that were copied for this node.
    """
    graph = tfdata["graphdict"]
    copied = []
    for group in sorted(graph[node]):
        if _type_of(group) != "aws_security_group" or group not in graph:
            continue
        if not graph[group]:
            helpers.safe_remove_connection(tfdata, node, group)
            graph[group].append(node)
            continue
        _give_node_its_own_group(tfdata, node, group)
        if "~" not in node:
            copied.append(group)
        links = list(graph[node])
        if group in links:
            links.remove(group)
        graph[node] = links
    return copied


def _detach_group_rule(tfdata: Dict[str, Any], rule: str) -> None:
    """Unlink what a security group rule names from everything else.

    Only nodes protected by a security group are drawn inside its boundary.
    """
    graph = tfdata["graphdict"]
    for named in sorted(graph[rule]):
        if named in graph and not graph[named]:
            helpers.delete_node(tfdata, named, remove_from_connections=False)
        for node in list(graph):
            helpers.safe_remove_connection(tfdata, node, named)


def _put_groups_in_boxes(
    tfdata: Dict[str, Any], node: str, skip_groups: List[str]
) -> None:
    """Where a box holds a node, have it hold the node's security groups.

    list_of_parents also matches numbered copies, which is what finds the
    group of a numbered copy (``aws_instance.web~1``).
    """
    graph = tfdata["graphdict"]
    references = [
        r for r in sorted(helpers.list_of_parents(graph, node)) if r not in skip_groups
    ]

    def is_security_group(name: str) -> bool:
        return helpers.get_no_module_name(name).startswith("aws_security_group")

    boxes = [
        r
        for r in references
        if helpers.is_group(r)
        and not is_security_group(r)
        and not helpers.get_no_module_name(r).startswith("aws_vpc")
    ]
    for group in [r for r in references if is_security_group(r)]:
        for box in boxes:
            if node in graph[box] and group not in graph[box]:
                graph[box].remove(node)
                graph[box].append(group)


def handle_sg_relationships(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Process security group relationships and reverse connections.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with SG relationships configured
    """
    # Every resource that names a security group, in a stable order
    bound_nodes = sorted(
        node
        for node in helpers.list_of_parents(tfdata["graphdict"], "aws_security_group.*")
        if not helpers.get_no_module_name(node).startswith("aws_security_group")
    )
    for node in bound_nodes:
        copied: List[str] = []
        if not helpers.is_group(node):
            copied = _bind_to_security_groups(tfdata, node)
        _put_groups_in_boxes(tfdata, node, skip_groups=copied)
    return tfdata


def duplicate_sg_connections(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle duplicate security group connections.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with duplicate SG connections resolved
    """
    results = helpers.find_common_elements(tfdata["graphdict"], "aws_security_group.")
    for i in range(0, len(results)):
        sg2 = results[i][1]
        common = results[i][2]
        if helpers.safe_remove_connection(tfdata, sg2, common):
            tfdata["graphdict"][sg2].append(common + str(i))
    return tfdata


def _named_like(nodes: Iterable[str], prefix: str) -> List[str]:
    """The nodes whose address, without its module, starts with a prefix."""
    return [n for n in nodes if helpers.get_no_module_name(n).startswith(prefix)]


def _move_groups_into_subnets(tfdata: Dict[str, Any], groups: List[str]) -> None:
    """Draw a security group in the subnets of what it protects, not its VPC."""
    graph = tfdata["graphdict"]
    for group in groups:
        for member in sorted(graph[group]):
            holders = sorted(helpers.list_of_parents(graph, member))
            if f"{group}~1" in holders:
                continue
            subnets = _named_like(holders, "aws_subnet")
            for subnet in [s for s in subnets if group not in graph[s]]:
                graph[subnet].append(group)
                helpers.safe_remove_connection(tfdata, subnet, member)
    for vpc in _named_like(graph, "aws_vpc"):
        for group in groups:
            helpers.safe_remove_connection(tfdata, vpc, group)


def aws_handle_sg(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Main handler for AWS security group processing.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with all SG relationships configured

    Why not config-driven: each shared security group is cloned per protected
    resource with numbered suffixes matching its instances, rule nodes are
    replaced by the resources they reference, and groups move from VPC to
    subnet level; this conditional per-node cloning has no transformer
    equivalent.
    """
    graph = tfdata["graphdict"]
    # Handle indirect association to resources via SG rule
    tfdata = handle_indirect_sg_rules(tfdata)
    # Main handler for SG relationships
    tfdata = handle_sg_relationships(tfdata)
    groups = helpers.list_of_dictkeys_containing(graph, "aws_security_group.")
    _move_groups_into_subnets(tfdata, groups)
    # Remove orphan security groups with no connections or parents
    for group in sorted(groups):
        if not graph[group] or not helpers.list_of_parents(graph, group, True):
            helpers.delete_node(tfdata, group)
    return tfdata


def _raise_count(tfdata: Dict[str, Any], lb: str, dependent: str) -> None:
    """Give a load balancer the highest count of what it serves, when counted."""
    metadata = tfdata["meta_data"]
    count = (metadata.get(dependent) or {}).get("count")
    current = (metadata.get(lb) or {}).get("count")
    if not count or not current or int(count) <= int(current):
        return
    metadata[lb]["count"] = int(count)
    for parent in helpers.list_of_parents(tfdata["graphdict"], lb):
        if parent in metadata:
            metadata[parent]["count"] = int(count)


def _move_lb_parents(tfdata: Dict[str, Any], lb: str, variant: str) -> None:
    """Draw the variant in the boxes that held the load balancer.

    Backward links from compute resources (Fargate, EC2) are removed: traffic
    flows LB -> ALB -> compute. Edge nodes (CloudFront, API Gateway) are in
    front of the load balancer, so theirs are right and stay.
    """
    graph = tfdata["graphdict"]
    for parent in sorted(helpers.list_of_parents(graph, lb)):
        parent_type = parent.split(".")[0]
        if parent_type in SHARED_SERVICES:
            continue
        if parent_type in GROUP_NODES:
            if parent_type == "aws_vpc":
                continue
            graph[parent].append(variant)
        elif parent_type in EDGE_NODES:
            continue
        # The SG handler may already have moved a multi-subnet load balancer
        helpers.safe_remove_connection(tfdata, parent, lb)


def _put_lb_in_subnets(tfdata: Dict[str, Any], lb: str, variant: str) -> None:
    """Draw a load balancer in its subnets, also when it links to nothing."""
    for subnet in _named_like(tfdata["graphdict"], "aws_subnet."):
        if helpers.safe_remove_connection(tfdata, subnet, lb):
            tfdata["graphdict"][subnet].append(variant)


def aws_handle_lb(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle load balancer type variants and connections.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with LB variants configured

    Why not config-driven: the consolidated load balancer is renamed to its
    variant read from the plan or HCL, the ELB service node is kept pointing at
    it, and the highest dependent count is propagated to it and its parents;
    variant selection with count propagation cannot be expressed declaratively.
    """
    graph, metadata = tfdata["graphdict"], tfdata["meta_data"]
    for lb in sorted(helpers.list_of_dictkeys_containing(graph, "aws_lb.")):
        if lb not in metadata:
            continue
        # Both views: the HCL may only say ${var.load_balancer_type}
        views = {
            "plan": tfdata.get("original_metadata", {}).get(lb),
            "hcl": metadata[lb],
        }
        lb_type = helpers.check_variant(lb, views, tfdata) or "aws_lb"
        variant = f"{lb_type}.elb"
        if not metadata.get(variant):
            metadata[variant] = copy.deepcopy(metadata[lb])
        # Before its links: a load balancer without any is drawn too
        if not graph.get(variant):
            graph[variant] = []
        for linked in sorted(graph[lb]):
            if linked.split(".")[0] not in SHARED_SERVICES:
                graph[variant].append(linked)
                helpers.safe_remove_connection(tfdata, lb, linked)
                _raise_count(tfdata, variant, linked)
            _move_lb_parents(tfdata, lb, variant)
        _put_lb_in_subnets(tfdata, lb, variant)
        # ELB service points TO ALB instances (correct direction)
        if variant not in graph.setdefault(lb, []):
            graph[lb].append(variant)
    return tfdata


_LAMBDA_ARN = re.compile(r"arn:aws[a-z-]*:lambda:[^:]+:[^:]+:function:([A-Za-z0-9_-]+)")


def aws_handle_agentcore_labels(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Mark AgentCore parts that speak MCP or A2A, and draw their MCP servers.

    Runs agentcore_project.enrich_agentcore: a gateway with protocol_type
    MCP and a runtime whose protocol is MCP or A2A get that in their label,
    and a gateway target with an mcp_server endpoint gets the server,
    outside AWS, by host name.

    Why not config-driven: the labels depend on attribute values (a
    protocol, an endpoint's host), and no config mechanism sets a label or
    creates a node from an attribute value; only this one place needs it
    (CO-010).
    """
    from modules import agentcore_project

    return agentcore_project.enrich_agentcore(tfdata)


def aws_handle_agentcore_gateway_targets(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Link a gateway target to the Lambda it calls when the ARN is literal.

    A target that names its function with a reference already has a
    Terraform edge to it, and AWS_FORCED_ORIGIN (the target listed before
    the gateway) draws gateway -> target -> function. A target whose
    ``lambda_arn`` is a literal ARN has no edge: this finds the function by
    the name in the ARN and adds the link, in Terraform's direction.

    Why not config-driven: the function is found by matching a name parsed
    out of an attribute value against each function's ``function_name``;
    no transformer matches resources by a parsed attribute value.
    """
    graph = tfdata["graphdict"]
    metadata = tfdata.get("original_metadata") or tfdata.get("meta_data") or {}
    functions = _nodes_of_type(graph, "aws_lambda_function")
    functions_by_name = {
        (metadata.get(f) or {}).get("function_name"): f
        for f in functions
        if isinstance((metadata.get(f) or {}).get("function_name"), str)
    }
    for target in _nodes_of_type(graph, "aws_bedrockagentcore_gateway_target"):
        if _nodes_of_type(graph[target], "aws_lambda_function") or any(
            target in graph[f] for f in functions
        ):
            continue
        for name in _LAMBDA_ARN.findall(str(metadata.get(target, ""))):
            function = functions_by_name.get(name)
            if function and target not in graph[function]:
                graph[function].append(target)
    return tfdata


def is_eks_auto_mode(tfdata: Dict[str, Any], cluster: str) -> bool:
    """Check if EKS cluster has auto mode enabled.

    Args:
        tfdata: Terraform data dictionary
        cluster: Cluster resource name

    Returns:
        True if auto mode is enabled
    """
    metadata = tfdata.get("meta_data", {}).get(cluster, {})
    compute_config = metadata.get("compute_config", {})

    # Convert string representation to list/dict if needed
    if isinstance(compute_config, str):
        if compute_config in ("[]", "{}"):
            return False
        try:
            compute_config = literal_eval(compute_config)
        except:
            return False

    # Handle list of configs (take first element)
    if isinstance(compute_config, list):
        compute_config = compute_config[0] if compute_config else {}

    if isinstance(compute_config, dict):
        if compute_config.get("node_pools"):
            return "system" in compute_config["node_pools"]
        return compute_config.get("enabled") == True
    return False


def aws_handle_eks(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle EKS cluster and node group configurations.

    Creates EKS service groups, expands auto mode clusters and links node
    groups to the instances they manage.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with EKS clusters and node groups configured

    Why not config-driven: placing node groups and Fargate profiles in subnets
    is (expand_to_numbered_instances). What stays depends on what the cluster
    runs on, which transformers cannot test: node groups, Fargate, auto mode,
    self-managed groups and Karpenter each place the control plane
    differently, and workers are matched by tag values.
    """
    # Process EKS resources in order
    tfdata = handle_eks_cluster_grouping(tfdata)
    tfdata = expand_eks_auto_mode_clusters(tfdata)
    tfdata = link_node_groups_to_worker_nodes(tfdata)
    return tfdata


def _self_managed_node_groups(tfdata: Dict[str, Any], cluster: str) -> List[str]:
    """Return the autoscaling groups that run a cluster's self-managed nodes.

    An ASG joins the cluster through the kubernetes.io/cluster/<name> tag, or
    through a launch template whose bootstrap script names the cluster.
    """
    graphdict = tfdata["graphdict"]
    original = tfdata.get("original_graphdict", {})
    cluster_name = str(tfdata["meta_data"].get(cluster, {}).get("name", ""))
    templates = [t for t in original.get(cluster, []) if "aws_launch_template" in t]
    asgs = []
    for asg in helpers.list_of_dictkeys_containing(graphdict, "aws_autoscaling_group"):
        base = asg.split("~")[0]
        tagged = cluster_name and (
            f"kubernetes.io/cluster/{cluster_name}"
            in str(tfdata["meta_data"].get(asg, {}))
        )
        launched = any(base in original.get(t, []) for t in templates)
        if tagged or launched:
            asgs.append(asg)
    return sorted(asgs)


def expand_eks_auto_mode_clusters(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Create numbered instances of EKS clusters with auto mode enabled.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with numbered auto cluster instances
    """
    graph, metadata = tfdata["graphdict"], tfdata["meta_data"]
    clusters = helpers.list_of_dictkeys_containing(graph, "aws_eks_cluster")
    cluster = next((c for c in clusters if is_eks_auto_mode(tfdata, c)), None)
    if not cluster:
        return tfdata
    parents = helpers.list_of_parents(graph, cluster)
    subnets = sorted(p for p in parents if "aws_subnet" in p)
    if len(subnets) <= 1:
        return tfdata

    copies = [f"{cluster}_{i}" for i in range(1, len(subnets) + 1)]
    for number, (subnet, copied) in enumerate(zip(subnets, copies), start=1):
        graph[copied] = []
        metadata[copied] = copy.deepcopy(metadata[cluster])
        managed_group = f"aws_group.aws_managed_ec2_{number}"
        graph[managed_group] = [copied]
        metadata[managed_group] = {}
        graph[subnet] = [managed_group if x == cluster else x for x in graph[subnet]]

    eks_service = "aws_eks_service.eks"
    graph[eks_service] = list(copies)
    metadata[eks_service] = {}

    # The control plane box gets the service, everything else the copies
    eks_group = f"aws_account.eks_control_plane_{cluster.split('.')[-1]}"
    for parent in parents:
        if parent != eks_group and cluster in graph.get(parent, []):
            index = graph[parent].index(cluster)
            graph[parent][index : index + 1] = reversed(copies)
    if helpers.safe_remove_connection(tfdata, eks_group, cluster):
        graph[eks_group].append(eks_service)
    helpers.delete_node(tfdata, cluster, delete_meta_data=True)
    return tfdata


def _box_control_plane(tfdata: Dict[str, Any], cluster: str) -> str:
    """Put a cluster in the box of the AWS-run account its control plane is in."""
    graph = tfdata["graphdict"]
    cluster_name = cluster.split(".")[-1]
    box = f"aws_account.eks_control_plane_{cluster_name}"
    if box not in graph:
        graph[box] = []
        tfdata["meta_data"][box] = {
            "type": "eks_service",
            "name": f"EKS Service - {cluster_name}",
        }
    if cluster not in graph[box]:
        graph[box].append(cluster)
    return box


def _show_cluster_by_its_workers(
    tfdata: Dict[str, Any], cluster: str, self_managed: List[str]
) -> None:
    """Take a cluster with workers of its own out of the network boxes.

    Self-managed autoscaling groups are its workers; their launch templates
    are just configuration and already draw an arrow into each group. One way
    only: an autoscaling group is drawn as a box, so an edge out of it would
    pull the control plane inside.
    """
    graph = tfdata["graphdict"]
    for box in _nodes_of_type(graph, "aws_vpc", "aws_subnet", "aws_az"):
        helpers.safe_remove_connection(tfdata, box, cluster)
    if self_managed:
        links = graph[cluster]
        graph[cluster] = [n for n in links if "aws_launch_template" not in n] + [
            a for a in self_managed if a not in links
        ]


def _number_cluster_per_subnet(tfdata: Dict[str, Any], cluster: str) -> None:
    """Draw a cluster without node groups (Karpenter) in each of its subnets."""
    graph = tfdata["graphdict"]
    subnets = sorted(n for n in graph if "aws_subnet" in n and cluster in graph[n])
    if len(subnets) < 2:
        return
    copies = transformers.number_node(
        tfdata, cluster, len(subnets), keep_links=False, keep_plan=False
    )
    for subnet, copied in zip(subnets, copies):
        helpers.safe_remove_connection(tfdata, subnet, cluster)
        graph[subnet].append(copied)
    graph[cluster] = list(copies)
    _add_karpenter(tfdata, copies, subnets)


def _add_karpenter(
    tfdata: Dict[str, Any], clusters: List[str], subnets: List[str]
) -> None:
    """Draw Karpenter beside each cluster copy, when the code shows it is used."""
    graph = tfdata["graphdict"]
    named = [n for n in graph if "karpenter" in n.lower()]
    roles = sorted(n for n in named if "aws_iam_role" in n)
    queues = sorted(n for n in named if "aws_sqs_queue" in n)
    tagged = any(
        "karpenter.sh/discovery" in str(tfdata["meta_data"].get(s, {}).get("tags", ""))
        for s in subnets
    )
    if not (roles or queues or tagged):
        return
    karpenters = [f"tv_karpenter.karpenter~{i}" for i in range(1, len(subnets) + 1)]
    for karpenter, cluster, subnet in zip(karpenters, clusters, subnets):
        graph[karpenter] = [cluster]
        tfdata["meta_data"][karpenter] = {"label": "Karpenter"}
        graph[subnet].append(karpenter)
    # The role nodes run with, through its instance profile
    for role in roles:
        if "aws_iam_instance_profile" in str(graph.get(role, [])):
            graph[role].extend(clusters)
    for queue in queues:
        if _receives_events(tfdata["original_graphdict"], queue):
            graph[queue].extend(karpenters)


def _receives_events(graph: Dict[str, List[str]], queue: str) -> bool:
    """Whether a CloudWatch event target sends to a queue.

    The event target references the queue, so the edge runs target -> queue;
    the queue's own list is usually empty.
    """
    return "aws_cloudwatch_event_target" in str(graph.get(queue, [])) or any(
        "aws_cloudwatch_event_target" in node and queue in targets
        for node, targets in graph.items()
    )


def handle_eks_cluster_grouping(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Create EKS service group and move control plane into it.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with EKS service groups created
    """
    graph = tfdata["graphdict"]
    has_managed_workers = any(
        "aws_eks_node_group" in n or "aws_eks_fargate_profile" in n for n in graph
    )
    for cluster in helpers.list_of_dictkeys_containing(graph, "aws_eks_cluster"):
        box = _box_control_plane(tfdata, cluster)
        # An auto mode cluster stays in its subnets, which run its nodes
        if is_eks_auto_mode(tfdata, cluster):
            continue
        self_managed = _self_managed_node_groups(tfdata, cluster)
        if has_managed_workers or self_managed:
            _show_cluster_by_its_workers(tfdata, cluster, self_managed)
        else:
            _number_cluster_per_subnet(tfdata, cluster)
    return tfdata


def _runs_node_group(tfdata: Dict[str, Any], worker: str, node_group_name: str) -> bool:
    """Whether an autoscaling group's or instance's tags or name say it runs
    a node group's nodes."""
    if worker not in tfdata["meta_data"]:
        return False
    tags = tfdata["meta_data"][worker].get("tags", {})
    if "aws_autoscaling_group" in worker:
        return (
            node_group_name in worker.split(".")[-1]
            or node_group_name in str(tags)
            or "eks:nodegroup-name" in str(tags)
        )
    return "eks:nodegroup-name" in str(tags) and node_group_name in str(
        tags.get("eks:nodegroup-name", "")
    )


def link_node_groups_to_worker_nodes(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Link node groups to EC2 instances or Auto Scaling Groups.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with worker nodes linked to node groups
    """
    graph, metadata = tfdata["graphdict"], tfdata["meta_data"]
    workers = helpers.list_of_dictkeys_containing(graph, "aws_autoscaling_group")
    workers += helpers.list_of_dictkeys_containing(graph, "aws_instance")
    for node_group in helpers.list_of_dictkeys_containing(graph, "aws_eks_node_group"):
        name = re.sub(r"[~\[\]]", "", node_group.split(".")[-1])
        for worker in workers:
            if worker not in graph[node_group] and _runs_node_group(
                tfdata, worker, name
            ):
                graph[node_group].append(worker)
        # If node group has no workers, add metadata note
        if not graph[node_group] and node_group in metadata:
            desired_size = metadata[node_group].get("desired_size", "")
            metadata[node_group][
                "note"
            ] = f"Manages worker nodes (count: {desired_size})"
    return tfdata


def helm_release_handler(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle helm_release resources by inspecting chart metadata.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with helm_release connections

    Why not config-driven: a Helm release reaches its cluster through the
    helm/kubernetes provider configuration, which Terraform's graph does not
    record as a resource edge, and the Karpenter chart is rebuilt as per-subnet
    pseudo-nodes; neither is expressible with transformers.
    """
    helm_releases = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], "helm_release"
    )
    eks_clusters = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], "aws_eks_cluster"
    )

    if not eks_clusters:
        return tfdata

    for release in helm_releases:
        chart_name = (
            tfdata.get("meta_data", {}).get(release, {}).get("chart", "").lower()
        )

        if chart_name == "karpenter":
            _handle_karpenter_release(tfdata, release)
        else:
            # Connect other helm releases to first EKS cluster
            if eks_clusters[0] not in tfdata["graphdict"][release]:
                tfdata["graphdict"][release].append(eks_clusters[0])

    return tfdata


def _handle_karpenter_release(tfdata: Dict[str, Any], release: str) -> None:
    """Handle Karpenter helm release by creating numbered instances per subnet.

    Args:
        tfdata: Terraform data dictionary
        release: Karpenter release resource name
    """
    graph, metadata = tfdata["graphdict"], tfdata["meta_data"]
    karpenter = release.replace("helm_release", "tv_karpenter")
    helpers.rename_node(
        tfdata, release, karpenter, update_connections=False, rename_meta_data=True
    )
    node_groups = [k for k in graph if "eks_node_group" in k]
    subnets = sorted(k for k in graph if "aws_subnet" in k and "private" in k.lower())
    clusters = helpers.list_of_dictkeys_containing(graph, "aws_eks_cluster")
    launch_templates = [k for k in graph if "aws_launch_template" in k]
    if not (subnets and node_groups):
        return

    # What launches each numbered node group: the clusters and the template
    launchers = list(clusters)
    if launch_templates:
        launchers.append(launch_templates[0].split("~")[0])
    numbered = [
        f"{node_groups[0].split('~')[0]}~{i}" for i in range(1, len(subnets) + 1)
    ]
    for i, (subnet, node_group) in enumerate(zip(subnets, numbered), start=1):
        graph[f"{karpenter}~{i}"] = [node_group]
        metadata[f"{karpenter}~{i}"] = copy.deepcopy(metadata[karpenter])
        if node_group not in graph:
            graph[node_group] = []
            metadata[node_group] = copy.deepcopy(metadata.get(node_groups[0], {}))
        graph[subnet].extend([node_group, f"{karpenter}~{i}"])
    for launcher in launchers:
        links = graph.setdefault(launcher, [])
        links.extend(ng for ng in numbered if ng not in links)

    unnumbered = [ng for ng in node_groups if "~" not in ng]
    for cluster in clusters:
        for node_group in unnumbered:
            helpers.safe_remove_connection(tfdata, cluster, node_group)
    unused_templates = [lt for lt in launch_templates if not graph.get(lt)]
    for node in [karpenter, *unnumbered, *unused_templates]:
        helpers.delete_node(
            tfdata, node, remove_from_connections=False, delete_meta_data=True
        )


def match_resources(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Match resources based on suffix patterns and dependencies.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with resources matched
    """

    # Match security groups to subnets by suffix
    tfdata["graphdict"] = match_sg_to_subnets(tfdata["graphdict"])
    # Keyed (for_each) subnets that share a copy number get one copy each
    _spread_copies_over_keyed_subnets(tfdata["graphdict"])
    # Link EC2 instances to IAM roles
    tfdata["graphdict"] = link_ec2_to_iam_roles(tfdata["graphdict"])
    # Place managed resources into matching subnets via subnet_id metadata
    place_resources_in_subnets(tfdata)
    # Gateway VPC endpoints belong to a VPC, not a subnet
    place_gateway_endpoints(tfdata)
    # Databases go in the subnets of their DB subnet group, or their VPC
    place_databases(tfdata)
    # Place regional (multi-AZ) NAT gateways in the public subnet of each AZ
    place_regional_nat_gateways(tfdata)
    # Connect load balancers to ECS services via target_group_arn
    link_lb_to_ecs_services(tfdata)
    # Drop empty generic placeholder nodes when real module-scoped siblings exist
    _dedupe_placeholder_nodes(tfdata)
    # Remove generic subnet references
    tfdata["graphdict"] = _remove_consolidated_subnet_refs(tfdata["graphdict"])
    # Final step: only now do we fill still-empty subnets with blank spacers so
    # graphviz renders their clusters. Running late means blanks are created
    # only when genuinely needed, not reactively stripped later.
    tfdata["graphdict"] = _fill_empty_groups_with_space(tfdata["graphdict"])
    return tfdata


def _is_internet_route(destination: Any, gateway: Any) -> bool:
    """Whether a route sends everything to an internet gateway."""
    return (
        destination == "0.0.0.0/0"
        and isinstance(gateway, str)
        and gateway.startswith("igw-")
    )


def _inline_routes_are_public(route_table: Dict[str, Any]) -> bool:
    """Whether one of a route table's own routes goes to the internet."""
    routes = route_table.get("route") or []
    return isinstance(routes, list) and any(
        _is_internet_route(
            route.get("cidr_block") or route.get("destination_cidr_block"),
            route.get("gateway_id"),
        )
        for route in routes
        if isinstance(route, dict)
    )


def _public_route_table_ids(tfdata: Dict[str, Any], nodes: List[str]) -> set:
    """Ids of the route tables with a default route to an internet gateway."""
    found = set()
    for node in nodes:
        attributes = _both_views(tfdata, node)
        if _type_of(node) == "aws_route_table" and "association" not in node:
            if _inline_routes_are_public(attributes):
                found.add(attributes.get("id"))
        # Standalone aws_route resources, when not inlined on the route table
        elif "aws_route." in node and "table" not in node:
            if _is_internet_route(
                attributes.get("destination_cidr_block"), attributes.get("gateway_id")
            ):
                found.add(attributes.get("route_table_id"))
    return {table for table in found if isinstance(table, str)}


def _collect_public_subnet_ids(tfdata: Dict[str, Any]) -> set:
    """Return the set of subnet IDs whose route table has an IGW default route.

    Traces the chain: subnet → route_table_association → route_table → routes,
    and collects the subnets whose route table contains a ``0.0.0.0/0`` entry
    pointing at an ``igw-*`` gateway. This is the authoritative definition of
    a public subnet in AWS and is independent of naming conventions.
    """
    nodes = _all_metadata_nodes(tfdata)
    public_tables = _public_route_table_ids(tfdata, nodes)
    associations = [
        _both_views(tfdata, node)
        for node in nodes
        if "aws_route_table_association" in helpers.get_no_module_name(node)
    ]
    return {
        a["subnet_id"]
        for a in associations
        if a.get("route_table_id") in public_tables
        and isinstance(a.get("subnet_id"), str)
    }


def _is_public_subnet(
    meta: Dict[str, Any], module_key: str = "", public_subnet_ids: set = None
) -> bool:
    """Return True when a subnet is intended for public-facing workloads.

    Priority:
      1. Route-table analysis: subnet is associated with an RT that has a
         ``0.0.0.0/0`` route to an IGW (authoritative).
      2. ``map_public_ip_on_launch == True``.
      3. ``tags.tier`` in {"pub", "public"}.
      4. ``tags.Name`` containing "-pub" / "public".
      5. ``module_key`` (for_each key) starting with "pub".
    """
    if public_subnet_ids is not None and meta.get("id") in public_subnet_ids:
        return True
    if meta.get("map_public_ip_on_launch") is True:
        return True
    tags = meta.get("tags") or {}
    if isinstance(tags, dict):
        tier = str(tags.get("tier", "")).lower()
        if tier in ("pub", "public"):
            return True
        name = str(tags.get("Name", "")).lower()
        if "-pub" in name or "public" in name:
            return True
    if module_key and module_key.lower().startswith(("pub", "public")):
        return True
    return False


def _subnet_module_key(subnet_node: str) -> str:
    """Extract the for_each key from a subnet node name, e.g. ``pvt-1``."""
    match = re.search(r'\["([^"]+)"\]', subnet_node)
    return match.group(1) if match else ""


def _public_subnets_by_zone(tfdata: Dict[str, Any]) -> Dict[str, str]:
    """The first public subnet in each availability zone, by zone id."""
    public_ids = _collect_public_subnet_ids(tfdata)
    found: Dict[str, str] = {}
    for subnet in _nodes_of_type(tfdata["graphdict"], "aws_subnet"):
        attributes = _both_views(tfdata, subnet)
        zone = attributes.get("availability_zone_id") or ""
        if not isinstance(zone, str) or not zone or zone in found:
            continue
        if _is_public_subnet(attributes, _subnet_module_key(subnet), public_ids):
            found[zone] = subnet
    return found


def _nat_address_zones(tfdata: Dict[str, Any], nat: str) -> List[str]:
    """The zone id of each address of a regional NAT gateway ("" if unknown)."""
    addresses = _plan_value(tfdata, nat, "regional_nat_gateway_address")
    zones = [
        entry.get("availability_zone_id") if isinstance(entry, dict) else ""
        for entry in (addresses if isinstance(addresses, list) else [])
    ]
    return [zone if isinstance(zone, str) else "" for zone in zones]


def place_regional_nat_gateways(tfdata: Dict[str, Any]) -> None:
    """Place regional (multi-AZ) NAT gateways into public subnets per AZ.

    Classic NAT gateways declare a single ``subnet_id`` and are handled by
    the aws_subnet expand_shared_children config. The regional variant
    (``availability_mode = "regional"``) has ``subnet_id = null`` and lists
    per-AZ ENIs under ``regional_nat_gateway_address``. We create one
    numbered NAT instance per AZ entry and drop each into a public subnet
    within that AZ.
    """
    graph = tfdata.get("graphdict", {})
    regional = [
        n
        for n in graph
        if "aws_nat_gateway" in n
        and "~" not in n
        and _plan_value(tfdata, n, "availability_mode") == "regional"
    ]
    if not regional:
        return
    public_subnets = _public_subnets_by_zone(tfdata)
    for nat in regional:
        placed = []
        for number, zone in enumerate(_nat_address_zones(tfdata, nat), start=1):
            subnet = public_subnets.get(zone)
            if not subnet:
                continue
            copied = transformers.copy_node(tfdata, nat, f"{nat}~{number}")
            placed.append(copied)
            if copied not in graph[subnet]:
                graph[subnet].append(copied)
        if placed:
            _move_links(graph, nat, placed)
            helpers.delete_node(tfdata, nat, remove_from_connections=False)


def _target_groups_by_arn(tfdata: Dict[str, Any], nodes: List[str]) -> Dict[str, str]:
    """Load balancer target groups whose ARN the plan knows."""
    found = {}
    for node in nodes:
        if "aws_lb_target_group" in helpers.get_no_module_name(node):
            arn = _plan_value(tfdata, node, "arn")
            if isinstance(arn, str) and arn.startswith("arn:"):
                found[arn] = node
    return found


def _load_balancers_for(graph: Dict[str, List[str]], target_group: str) -> List[str]:
    """The load balancers in front of a target group.

    Terraform's graph usually links them; otherwise every load balancer is.
    Variant nodes (aws_alb, aws_nlb) are preferred, as the aws_lb above them
    should not connect to the ECS service directly: traffic flows ELB -> ALB
    -> Fargate.
    """
    found = [n for n, links in graph.items() if target_group in links and "aws_lb" in n]
    found = found or _nodes_of_type(graph, "aws_lb", "aws_alb", "aws_nlb")
    return _nodes_of_type(found, "aws_alb", "aws_nlb") or found


def _zone_of(tfdata: Dict[str, Any], node: str) -> str:
    """The availability zone of the subnet a node is in, or ""."""
    graph = tfdata["graphdict"]
    for subnet in _nodes_of_type(helpers.containers_of(graph, node), "aws_subnet"):
        attributes = _both_views(tfdata, subnet)
        zone = attributes.get("availability_zone_id") or attributes.get(
            "availability_zone"
        )
        if isinstance(zone, str) and zone:
            return zone
    return ""


def _link_within_zones(
    tfdata: Dict[str, Any], sources: List[str], targets: List[str]
) -> None:
    """Link numbered copies to the ones in the same availability zone.

    Each resource type is numbered independently, so matching suffixes don't
    guarantee matching zones: the zone of each copy's subnet does.
    """
    graph = tfdata["graphdict"]
    target_in: Dict[str, str] = {}
    for target in targets:
        target_in.setdefault(_zone_of(tfdata, target), target)
    target_in.pop("", None)
    for source in sources:
        target = target_in.get(_zone_of(tfdata, source))
        if target and target not in graph[source]:
            graph[source].append(target)


def _service_target_groups(
    tfdata: Dict[str, Any], service: str, by_arn: Dict[str, str]
) -> List[str]:
    """The target groups an ECS service's load_balancer blocks name."""
    blocks = _plan_value(tfdata, service, "load_balancer")
    if not isinstance(blocks, list):
        return []
    arns = [b.get("target_group_arn") for b in blocks if isinstance(b, dict)]
    return [by_arn[a] for a in arns if isinstance(a, str) and a in by_arn]


def link_lb_to_ecs_services(tfdata: Dict[str, Any]) -> None:
    """Add LB → ECS service edges by matching target_group_arn.

    When Terraform plan has resolved ARNs rather than HCL references the
    ``aws_ecs_service.load_balancer[].target_group_arn`` never produces a
    graph edge. Match ARNs on the target group against the ECS service to
    recover the missing connection.
    """
    graph = tfdata.get("graphdict", {})
    nodes = _all_metadata_nodes(tfdata)
    by_arn = _target_groups_by_arn(tfdata, nodes)
    target_groups = [
        group
        for node in nodes
        if "aws_ecs_service" in helpers.get_no_module_name(node)
        for group in _service_target_groups(tfdata, node, by_arn)
    ]
    # May be consolidated or renamed to a variant
    services = [
        n
        for n in graph
        if any(t in n for t in ("aws_fargate", "aws_ec2ecs", "aws_ecs_service"))
        and "cluster" not in n
    ]
    for group in target_groups:
        balancers = _load_balancers_for(graph, group)
        numbered = [b for b in balancers if "~" in b]
        if numbered and any("~" in s for s in services):
            _link_within_zones(tfdata, numbered, [s for s in services if "~" in s])
            continue
        for balancer in balancers:
            graph[balancer].extend(s for s in services if s not in graph[balancer])


def _dedupe_placeholder_nodes(tfdata: Dict[str, Any]) -> None:
    """Remove empty generic placeholder nodes when real module-scoped nodes exist.

    ``IMPLIED_CONNECTIONS`` and some handlers create generic nodes like
    ``aws_ecr_repository.ecr`` for diagram clarity. When the user's stack
    actually declares multiple real ECR repositories the generic node shows
    up as a confusing duplicate. Drop it when real siblings exist and it has
    no children of its own.
    """
    graph = tfdata.get("graphdict", {})
    for node in _nodes_of_type(list(graph), "aws_ecr_repository"):
        # Only the generic (module-less) node, and only while it is empty
        if "module." in node or graph[node]:
            continue
        siblings = [n for n in _nodes_of_type(graph, "aws_ecr_repository") if n != node]
        if siblings:
            _move_links(graph, node, siblings)
            helpers.delete_node(
                tfdata, node, remove_from_connections=False, delete_meta_data=True
            )


def _subnet_ids_in(value: Any) -> List[str]:
    """The resolved subnet ids (``subnet-0abc...``) in a list."""
    if not isinstance(value, list):
        return []
    return [s for s in value if isinstance(s, str) and s.startswith("subnet-")]


def _blocks(value: Any) -> List[Dict[str, Any]]:
    """Nested blocks as the plan lists them."""
    return [b for b in value if isinstance(b, dict)] if isinstance(value, list) else []


def _collect_subnet_ids_from_meta(meta: Dict[str, Any]) -> List[str]:
    """Collect all subnet ID references from a resource's metadata.

    Inspects common Terraform fields that reference subnets:
    ``subnet_id``, ``subnets``, ``subnet_ids``, and
    ``network_configuration[0].subnets`` (ECS services, Fargate).

    Returns a list of subnet-id strings (e.g. ``subnet-0abc...``).
    """
    subnet_id = meta.get("subnet_id")
    ids = [subnet_id] if isinstance(subnet_id, str) and subnet_id else []
    for key in ("subnets", "subnet_ids"):
        ids.extend(_subnet_ids_in(meta.get(key)))
    for block in _blocks(meta.get("network_configuration")):
        ids.extend(_subnet_ids_in(block.get("subnets")))
    # aws_lb / aws_nlb can declare subnets via subnet_mapping blocks
    for block in _blocks(meta.get("subnet_mapping")):
        ids.extend(_subnet_ids_in([block.get("subnet_id")]))
    return ids


# Database types, after consolidation and variants (aws_db_instance with
# engine postgres is drawn as aws_rds_postgres). Aurora always keeps a
# writer and readers across zones; other engines only when Multi-AZ.
_DATABASE_PREFIXES = ("aws_rds_", "aws_db_instance.")
_AURORA_PREFIXES = ("aws_rds_aurora", "aws_rds_cluster")


def _db_subnet_group_of(
    tfdata: Dict[str, Any], database: str, groups: List[str]
) -> str:
    """The DB subnet group a database is in, by link, reference or name."""
    graph = tfdata["graphdict"]
    for group in groups:
        if database in graph.get(group, []):
            return group
    name = _known_value(tfdata, database, "db_subnet_group_name")
    if not isinstance(name, str):
        return ""
    reference = re.search(r"aws_db_subnet_group\.[\w-]+", name)
    for group in groups:
        if reference and _address(group) == reference.group(0):
            return group
    named = [g for g in groups if _known_value(tfdata, g, "name") == name]
    return named[-1] if named and not name.startswith("${") else ""


def _address(node: str) -> str:
    """A node's Terraform address, without module path or copy number."""
    return helpers.get_no_module_name(node).split("~")[0]


def _db_group_subnets(
    tfdata: Dict[str, Any], group: str, subnets: List[str]
) -> List[str]:
    """The subnets of a DB subnet group, by id, or by the names in its source."""
    by_id = {_known_value(tfdata, s, "id"): s for s in subnets}
    for view in ("original_metadata", "meta_data"):
        ids = (tfdata.get(view, {}).get(group) or {}).get("subnet_ids")
        ids = [i for i in ids if isinstance(i, str)] if isinstance(ids, list) else []
        found = [by_id[i] for i in ids if i in by_id]
        if found:
            return list(dict.fromkeys(found))
    source = str(_known_value(tfdata, group, "subnet_ids") or "")
    named = [
        subnet
        for reference in re.findall(r"aws_subnet\.[\w-]+", source)
        for subnet in subnets
        if _address(subnet) == reference or _address(subnet).startswith(f"{reference}[")
    ]
    return list(dict.fromkeys(named))


def _runs_in_several_zones(tfdata: Dict[str, Any], database: str) -> bool:
    """Whether a database has a standby or readers in other zones."""
    if _address(database).startswith(_AURORA_PREFIXES):
        return True
    # A boolean the plan knows: True here is the value, not "unknown"
    return any(
        (tfdata.get(view, {}).get(database) or {}).get("multi_az")
        in (True, "true", "True")
        for view in ("original_metadata", "meta_data")
    )


def _is_database(node: str) -> bool:
    """Whether a node is a database not numbered yet."""
    return (
        "~" not in node
        and _address(node).startswith(_DATABASE_PREFIXES)
        and not _address(node).startswith("aws_rds_cluster_parameter")
    )


def place_databases(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Draw each RDS database in the subnets of its DB subnet group.

    A Multi-AZ instance or an Aurora cluster gets a numbered copy in each of
    the group's subnets, as it runs a standby or readers in each zone. A
    single-AZ instance runs in one subnet the plan cannot name, so it is
    drawn in the VPC around those subnets. Without this, a database whose
    subnet group name was only known after apply was drawn outside every
    VPC, and one with a resolved name in the group's first subnet only.
    """
    graph = tfdata.get("graphdict", {})
    subnets = _nodes_of_type(graph, "aws_subnet")
    groups = _nodes_of_type(
        dict.fromkeys([*graph, *tfdata.get("meta_data", {})]), "aws_db_subnet_group"
    )
    for database in [n for n in graph if _is_database(n)]:
        group = _db_subnet_group_of(tfdata, database, groups)
        inside = _db_group_subnets(tfdata, group, subnets) if group else []
        if not inside:
            continue
        for subnet in subnets:
            helpers.safe_remove_connection(tfdata, subnet, database)
        if len(inside) > 1 and _runs_in_several_zones(tfdata, database):
            _split_over_subnets(tfdata, database, inside)
            continue
        for vpc in transformers._boxes_above(tfdata, inside[0], "aws_vpc", "aws_az"):
            if database not in graph[vpc]:
                graph[vpc].append(database)
    return tfdata


def place_gateway_endpoints(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Draw each gateway VPC endpoint (S3, DynamoDB) in its own VPC.

    A gateway endpoint has no subnet or network interface: it is a route
    target in the VPC's route tables. Interface endpoints have one network
    interface per subnet and are drawn in those subnets (numbered copies,
    see AWS_MULTI_INSTANCE_PATTERNS). This takes a gateway endpoint out of
    any subnet and, when it is in no VPC yet, adds it to the VPC whose id
    matches its vpc_id (plans with resolved ids carry no graph edge to it).
    """
    graph = tfdata.get("graphdict", {})
    vpcs = _nodes_of_type(graph, "aws_vpc")
    vpc_by_id = {_known_value(tfdata, v, "id"): v for v in vpcs}
    for node in _nodes_of_type(graph, "aws_vpc_endpoint"):
        if _known_value(tfdata, node, "vpc_endpoint_type") != "Gateway":
            continue
        for subnet in _nodes_of_type(graph, "aws_subnet"):
            helpers.safe_remove_connection(tfdata, subnet, node)
        vpc_id = _known_value(tfdata, node, "vpc_id")
        if vpc_id in vpc_by_id and vpc_id and not any(node in graph[v] for v in vpcs):
            graph[vpc_by_id[vpc_id]].append(node)
    return tfdata


_PLACEMENT_ATTRIBUTES = (
    "id",
    "subnet_id",
    "subnets",
    "subnet_ids",
    "subnet_mapping",
    "network_configuration",
    "db_subnet_group_name",
    "name",
    "vpc_id",
)


def _placement_attributes(tfdata: Dict[str, Any], node: str) -> Dict[str, Any]:
    """The attributes that say where a node is, without empty ones."""
    values = {key: _plan_value(tfdata, node, key) for key in _PLACEMENT_ATTRIBUTES}
    return {key: v for key, v in values.items() if v not in (None, "", [])}


def _original_types() -> Dict[str, str]:
    """Variant type -> the type it is renamed from (aws_fargate -> aws_ecs_service)."""
    return {
        variant: original
        for original, variants in NODE_VARIANTS.items()
        for variant in helpers.variant_types(variants)
    }


def _placement_of(
    tfdata: Dict[str, Any], base: str, instances: List[str]
) -> Dict[str, Any]:
    """Where a resource is, from its own attributes or those it was renamed from.

    Consolidated and variant renames can detach subnet metadata from the
    current graph node. When it has none, this looks for a resource of the
    same type, or the type before the rename, that does.
    """

    def says_where(attributes: Dict[str, Any]) -> bool:
        return bool(
            _collect_subnet_ids_from_meta(attributes)
            or attributes.get("db_subnet_group_name")
        )

    own = _placement_attributes(tfdata, base) or _placement_attributes(
        tfdata, instances[0]
    )
    if says_where(own):
        return own
    metadata_nodes = _all_metadata_nodes(tfdata)
    original_type = _original_types().get(_type_of(base))
    # A resource with metadata of its own and no subnet in it is not in
    # a subnet (an S3 gateway endpoint, a Lambda outside the VPC); only
    # a renamed node borrows a same-typed resource's subnets.
    if not original_type and any(n in metadata_nodes for n in [base, *instances]):
        return own
    for node in _nodes_of_type(metadata_nodes, _type_of(base), original_type or ""):
        attributes = _placement_attributes(tfdata, node)
        if says_where(attributes):
            return attributes
    return own


def _instances_by_base(graph: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Each resource that can be placed in a subnet, with its numbered copies."""
    found: Dict[str, List[str]] = {}
    for node in graph:
        if _type_of(node) not in (
            "aws_subnet",
            "aws_vpc",
            "aws_az",
            "tv_blank",
            "aws_group",
        ):
            found.setdefault(node.split("~")[0], []).append(node)
    return found


def _has_drawn_variant(graph: Dict[str, List[str]], node: str) -> bool:
    """Whether an aws_lb is drawn as its variant (aws_alb) in the subnets.

    The aws_lb itself is then the one "ELB" icon above them, outside any
    subnet.
    """
    resource_type, _, name = helpers.get_no_module_name(node).partition(".")
    return resource_type == "aws_lb" and any(
        helpers.get_no_module_name(n).startswith(
            (f"aws_alb.{name}", f"aws_nlb.{name}", f"aws_gwlb.{name}")
        )
        for n in graph
    )


def _db_subnet_ids_by_group_name(tfdata: Dict[str, Any]) -> Dict[str, List[str]]:
    """Subnet ids of each DB subnet group, which a database refers to by name."""
    found = {}
    for node in _all_metadata_nodes(tfdata):
        if "aws_db_subnet_group" in helpers.get_no_module_name(node):
            group = _placement_attributes(tfdata, node)
            ids = group.get("subnet_ids", [])
            if isinstance(group.get("name"), str) and isinstance(ids, list):
                found[group["name"]] = [i for i in ids if isinstance(i, str)]
    return found


def _subnet_ids_of(
    placement: Dict[str, Any], db_groups: Dict[str, List[str]]
) -> List[str]:
    """The subnets a resource names, itself or through its DB subnet group."""
    group_name = placement.get("db_subnet_group_name")
    return _collect_subnet_ids_from_meta(placement) or (
        db_groups.get(group_name, []) if isinstance(group_name, str) else []
    )


def place_resources_in_subnets(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Place managed resources into the subnets their metadata references.

    Many Terraform resources (EC2 instances, ECS services, RDS) record the
    subnet they live in via ``subnet_id``/``subnets``/``subnet_ids`` fields.
    When the plan contains resolved AWS IDs (not HCL references), the
    standard terraform-graph edges don't link them to subnet nodes, so they
    end up floating at the top level. This function matches those IDs
    against known subnet nodes and adds containment edges.

    Numbered resource instances (``foo~1``, ``foo~2``) are distributed
    round-robin across matching subnets so each instance lands in a
    distinct AZ/subnet. A load balancer spans its subnets, so it is split
    into a copy in each.
    """
    graph = tfdata.get("graphdict", {})
    subnet_by_id = {
        _plan_value(tfdata, s, "id"): s for s in _nodes_of_type(graph, "aws_subnet")
    }
    subnet_by_id = {i: s for i, s in subnet_by_id.items() if isinstance(i, str) and i}
    if not subnet_by_id:
        return tfdata
    db_groups = _db_subnet_ids_by_group_name(tfdata)

    for base, instances in _instances_by_base(graph).items():
        placement = _placement_of(tfdata, base, instances)
        ids = _subnet_ids_of(placement, db_groups)
        subnets = list(dict.fromkeys(subnet_by_id[i] for i in ids if i in subnet_by_id))
        if not subnets or _has_drawn_variant(graph, base):
            continue
        is_load_balancer = _type_of(base) in (
            "aws_lb",
            "aws_alb",
            "aws_nlb",
            "aws_gwlb",
        )
        if is_load_balancer and len(instances) == 1 and len(subnets) > 1:
            _split_over_subnets(tfdata, instances[0], subnets)
            continue
        for index, instance in enumerate(sorted(instances)):
            subnet = subnets[index % len(subnets)]
            if instance not in graph[subnet]:
                graph[subnet].append(instance)

    # Ensure VPC → AZ edges exist so subnets render inside the VPC
    _link_vpcs_to_az_nodes(tfdata)
    return tfdata


def _link_vpcs_to_az_nodes(tfdata: Dict[str, Any]) -> None:
    """Add VPC → AZ edges based on each subnet's vpc_id metadata.

    The ``insert_intermediate_node`` subnet handler only wires AZ nodes when
    a VPC→subnet edge already exists. When dependencies flow through
    unresolved locals the terraform-graph skips that edge, leaving AZ nodes
    (and therefore subnets) orphaned. Match subnets' ``vpc_id`` against VPC
    nodes' ``id`` to reconstruct the containment edge.
    """
    graph = tfdata.get("graphdict", {})
    vpc_by_id = {
        _plan_value(tfdata, v, "id"): v for v in _nodes_of_type(graph, "aws_vpc")
    }
    vpc_by_id = {i: v for i, v in vpc_by_id.items() if isinstance(i, str) and i}
    for zone in _nodes_of_type(graph, "aws_az"):
        vpc_ids = [
            _plan_value(tfdata, subnet, "vpc_id")
            for subnet in _nodes_of_type(graph[zone], "aws_subnet")
        ]
        vpcs = [vpc_by_id[i] for i in vpc_ids if isinstance(i, str) and i in vpc_by_id]
        # Its subnets' first VPC that does not hold the zone box yet
        vpc = next((v for v in vpcs if zone not in graph[v]), None)
        if vpc:
            graph[vpc].append(zone)


def _remove_redundant_blanks(graphdict: Dict[str, List[str]]) -> None:
    """Drop tv_blank placeholders from subnets that gained real children.

    Blank nodes exist solely to force graphviz to render empty group
    clusters. Once a subnet has a real child the placeholder is redundant
    and any orphaned blank node (no remaining parent) is deleted outright
    to keep it out of the graph export.
    """
    for node, children in graphdict.items():
        no_mod = helpers.get_no_module_name(node)
        if not no_mod.startswith("aws_subnet."):
            continue
        has_real_child = any(
            not helpers.get_no_module_name(c).startswith("tv_blank.") for c in children
        )
        if has_real_child:
            graphdict[node] = [
                c
                for c in children
                if not helpers.get_no_module_name(c).startswith("tv_blank.")
            ]

    # Drop any blank nodes no longer referenced by any parent
    referenced = set()
    for children in graphdict.values():
        for c in children:
            if helpers.get_no_module_name(c).startswith("tv_blank."):
                referenced.add(c)
    for node in list(graphdict.keys()):
        if (
            helpers.get_no_module_name(node).startswith("tv_blank.")
            and node not in referenced
        ):
            del graphdict[node]


def _fill_empty_groups_with_space(
    graphdict: Dict[str, List[str]],
) -> Dict[str, List[str]]:
    """Connect orphaned group nodes to blank nodes.

    Args:
        graphdict: Resource graph dictionary

    Returns:
        Updated graphdict with orphaned group nodes connected to blank nodes
    """
    counter = 1

    for resource in list(graphdict.keys()):
        # Check if resource starts with any GROUP_NODES prefix
        resource_type = helpers.get_no_module_name(resource).split(".")[0]
        if resource_type == "aws_subnet" or resource_type == "aws_vpc":
            # Check if resource has any outgoing connections
            if not graphdict.get(resource):
                # Always use a unique counter to avoid shared blank nodes
                # across multiple VPCs/subnets (causes overlapping clusters)
                blank_node = f"tv_blank.empty~{counter}"
                counter += 1
                graphdict[resource] = [blank_node]
                # Ensure blank node exists in graph
                if blank_node not in graphdict:
                    graphdict[blank_node] = []

    return graphdict


def _remove_consolidated_subnet_refs(
    graphdict: Dict[str, List[str]],
) -> Dict[str, List[str]]:
    """Remove generic consolidated subnet references from VPC.

    Args:
        graphdict: Resource graph dictionary

    Returns:
        Updated graphdict with consolidated subnets removed
    """

    # Remove generic subnet references from VPCs
    for resource in list(graphdict.keys()):
        if "aws_vpc" in resource:
            # Keep only numbered subnets and non-subnet resources
            graphdict[resource] = [
                conn
                for conn in graphdict[resource]
                if not ("aws_subnet" in conn and "~" not in conn and "[" not in conn)
            ]

    return graphdict


def link_ec2_to_iam_roles(terraform_data: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Link EC2 instances to IAM roles via instance profiles.

    Args:
        terraform_data: Resource graph dictionary

    Returns:
        Updated graph with EC2-IAM links
    """
    profile_to_role = {
        linked: node
        for node, links in sorted(terraform_data.items())
        if "aws_iam_role" in node
        for linked in links
        if "aws_iam_instance_profile" in linked
    }
    for profile in sorted(p for p in terraform_data if p in profile_to_role):
        role_links = terraform_data[profile_to_role[profile]]
        for linked in terraform_data[profile]:
            if "aws_instance" in linked and linked not in role_links:
                role_links.append(linked)
    return terraform_data


def link_sqs_queue_policy(terraform_data: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Link SQS queues to resources via queue policies.

    Args:
        terraform_data: Resource graph dictionary

    Returns:
        Updated graph with SQS queue links
    """
    policy_to_queue = {
        linked: node
        for node, links in sorted(terraform_data.items())
        if "aws_sqs_queue" in node
        for linked in links
        if "aws_sqs_queue_policy." in linked
    }
    for node, links in sorted(terraform_data.items()):
        for linked in links:
            queue = policy_to_queue.get(linked)
            # The queue itself points at its policy: linking it to
            # itself drew an arrow from the queue back into the queue
            if queue and queue != node and queue not in links:
                links.append(queue)
    return terraform_data


def _own_copies(
    graph: Dict[str, List[str]], children: List[str], position: int
) -> List[str]:
    """A subnet's children with each numbered one swapped for copy ``position``."""
    found = []
    for child in children:
        base, separator, number = child.rpartition("~")
        own = f"{base}~{position}"
        found.append(own if separator and number.isdigit() and own in graph else child)
    return list(dict.fromkeys(found))


def _spread_copies_over_keyed_subnets(graph: Dict[str, List[str]]) -> None:
    """Give each subnet of a for_each set its own numbered copy.

    Subnets made with for_each are numbered by key, so each comes out as
    copy ``~1`` (``aws_subnet.app["az1"]~1``, ``aws_subnet.app["az2"]~1``).
    A resource placed in all of them is split into copies ``~1``, ``~2``,
    but matching by copy number then put copy 1 in every subnet, and the
    zone boxes nested inside each other (issue #313). Here the subnets of
    one set are taken in order and the n-th gets copy ``~n`` of each
    numbered resource it holds, when that copy exists.
    """
    sets: Dict[str, List[str]] = {}
    for node in graph:
        match = re.match(r'^(.*aws_subnet\.[^.\[]+)\["[^"]*"\]~(\d+)$', node)
        if match:
            sets.setdefault(match.group(1), []).append(node)
    for subnets in sets.values():
        numbers = {s.rsplit("~", 1)[1] for s in subnets}
        if len(numbers) == len(subnets):
            continue
        for position, subnet in enumerate(sorted(subnets), start=1):
            graph[subnet] = _own_copies(graph, graph[subnet], position)


def match_sg_to_subnets(terraform_data: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Match security groups to subnets by suffix pattern.

    Args:
        terraform_data: Resource graph dictionary

    Returns:
        Updated graph with SG-subnet matches
    """
    # Subnets of one resource, and the security groups any of them holds
    sets: Dict[str, List[str]] = {}
    for node in sorted(terraform_data):
        if "aws_subnet" in node.lower():
            sets.setdefault(re.sub(r"\[\d+\]~\d+$", "", node), []).append(node)
    for subnets in sets.values():
        groups = sorted(
            {
                re.sub(r"~\d+$", "", linked)
                for subnet in subnets
                for linked in terraform_data[subnet]
                if "aws_security_group" in linked
            }
        )
        for subnet in subnets:
            number = re.search(r"~(\d+)$", subnet)
            own = [f"{group}~{number.group(1)}" for group in groups] if number else []
            links = terraform_data[subnet]
            links.extend(g for g in own if g in terraform_data and g not in links)
    return terraform_data


def _bucket_named_by(reference: Any) -> str:
    """The bucket an expression such as "${aws_s3_bucket.source.id}" names."""
    found = re.search(r"\$\{(aws_s3_bucket\.[\w-]+)", str(reference or ""))
    return found.group(1) if found else ""


def _replication_destination(config: Dict[str, Any]) -> str:
    """The bucket the first rule of a replication configuration copies to."""
    rules = config.get("rule") or [{}]
    destinations = rules[0].get("destination") if isinstance(rules[0], dict) else None
    if not isinstance(destinations, list) or not destinations:
        return ""
    first = destinations[0]
    return _bucket_named_by(first.get("bucket")) if isinstance(first, dict) else ""


def aws_link_s3_replication(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Draw an arrow from a replicated bucket to its copy in another region.

    Why not config-driven: the destination bucket is in a nested block of the
    replication rule, and a bucket is named there by its ARN expression;
    link_by_metadata_pattern links to one fixed resource, not to the one an
    attribute names.
    """
    graph = tfdata["graphdict"]
    configurations = [
        config
        for resource_list in (tfdata.get("all_resource") or {}).values()
        for resource in resource_list
        for config in (
            resource.get("aws_s3_bucket_replication_configuration") or {}
        ).values()
        if isinstance(config, dict)
    ]
    for config in configurations:
        source = _bucket_named_by(config.get("bucket"))
        destination = _replication_destination(config)
        in_region_box = any(
            box.startswith("tv_aws_region.")
            for box in helpers.containers_of(graph, source)
        )
        if in_region_box and destination and destination not in graph[source]:
            graph[source].append(destination)
    return tfdata
