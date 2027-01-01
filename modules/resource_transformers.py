"""Generic resource transformation operations for All Cloud providers.

Provides reusable building blocks for mutating tfdata['graphdict'] to create
professional cloud architecture diagrams. Each transformer is a pure function
that can be composed via configuration.
"""

from typing import Dict, List, Any, Callable, Optional, Set
import copy
import re
import modules.helpers as helpers


def expand_to_numbered_instances(
    tfdata: Dict[str, Any],
    resource_pattern: str,
    subnet_key: str = "subnet_ids",
    skip_if_numbered: bool = True,
    inherit_connections: bool = True,
    parent_pattern: str = "aws_subnet",
    default_parent_name: str = "",
) -> Dict[str, Any]:
    """Expand single resource into numbered instances (~1, ~2, ~3) per subnet.

    Args:
        tfdata: Terraform data dictionary
        resource_pattern: Pattern to match resources (e.g., "aws_eks_node_group")
        subnet_key: Metadata key containing subnet references
        skip_if_numbered: Skip resources already containing ~
        inherit_connections: If True, numbered instances inherit base resource connections.
                            If False, numbered instances start with empty connections.
                            Use False for visual-only resources (ElastiCache multi-AZ),
                            True for actual instances (EKS nodes, ASG instances).
        parent_pattern: Group nodes to spread instances across. Defaults to
                        "aws_subnet" for the existing AWS handlers; Azure and GCP
                        pass their own subnet type.
        default_parent_name: Word in the names of the subnets to use when the
                        resource lists none, such as "private" (off when empty)

    Returns:
        Updated tfdata with numbered instances
    """
    resources = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], resource_pattern
    )
    subnets = helpers.list_of_dictkeys_containing(tfdata["graphdict"], parent_pattern)
    placed = set()

    for resource in list(resources):
        if skip_if_numbered and "~" in resource:
            continue

        # Get subnet references from metadata
        subnet_ids = tfdata["meta_data"].get(resource, {}).get(subnet_key, [])
        if isinstance(subnet_ids, str):
            subnet_ids = [subnet_ids]
        if not isinstance(subnet_ids, list):
            # "known after apply" markers arrive as bool True
            subnet_ids = []

        # Find matching subnets: by the addresses the source names, since on a
        # first deploy no subnet has an id yet and matching by id would put a
        # resource for the private subnets in the public ones too (issue #342)
        matching_subnets = helpers.nodes_named_by(subnets, subnet_ids)
        if not matching_subnets:
            for subnet in subnets:
                subnet_id = tfdata["meta_data"].get(subnet, {}).get("id", "")
                if not isinstance(subnet_id, str):
                    # "known after apply" markers arrive as bool True; treat them
                    # like an unresolved (empty) id, which matches any reference
                    subnet_id = ""
                if any(subnet_id in str(sid) for sid in subnet_ids):
                    matching_subnets.append(subnet)
        if not subnet_ids and default_parent_name:
            matching_subnets = [s for s in subnets if default_parent_name in s.lower()]

        matching_subnets = sorted(matching_subnets)

        # Create numbered instances if multiple subnets
        if len(matching_subnets) > 1:
            for i, subnet in enumerate(matching_subnets, start=1):
                numbered = f"{resource}~{i}"
                placed.add(numbered)
                # Inherit connections based on parameter
                if inherit_connections:
                    tfdata["graphdict"][numbered] = list(
                        tfdata["graphdict"].get(resource, [])
                    )
                else:
                    # Visual-only instances start with empty connections
                    tfdata["graphdict"][numbered] = []
                tfdata["meta_data"][numbered] = copy.deepcopy(
                    tfdata["meta_data"].get(resource, {})
                )

                # Add to subnet
                if numbered not in tfdata["graphdict"][subnet]:
                    tfdata["graphdict"][subnet].append(numbered)

                # Remove unnumbered from subnet
                helpers.safe_remove_connection(tfdata, subnet, resource)

            # Anything else pointing at a real instance (an EKS cluster, an IAM
            # role) would be left pointing at a deleted node, which draws no
            # arrow at all, so point it at every numbered instance instead.
            # Visual-only copies are matched to their callers later, per subnet
            numbered_all = [
                f"{resource}~{i}" for i in range(1, len(matching_subnets) + 1)
            ]
            for node, targets in tfdata["graphdict"].items():
                if inherit_connections and resource in targets and node not in subnets:
                    idx = targets.index(resource)
                    targets[idx : idx + 1] = [
                        n for n in numbered_all if n not in targets
                    ]

            # Delete original
            helpers.delete_node(
                tfdata, resource, remove_from_connections=False, delete_meta_data=True
            )

        elif len(matching_subnets) == 1:
            # Single subnet - add if not present
            if resource not in tfdata["graphdict"][matching_subnets[0]]:
                tfdata["graphdict"][matching_subnets[0]].append(resource)

    # Cleanup: Ensure each subnet only contains numbered instances assigned to it
    # This prevents overlapping connections where subnet_a contains both resource~1 and resource~2
    subnets = helpers.list_of_dictkeys_containing(tfdata["graphdict"], parent_pattern)
    for subnet_idx, subnet in enumerate(sorted(subnets), start=1):
        subnet_connections = tfdata["graphdict"].get(subnet, [])[:]

        for connection in subnet_connections:
            # Check if this is a numbered instance
            match = re.search(r"(.+)~(\d+)$", connection)
            if match and connection not in placed:
                instance_num = int(match.group(2))

                # If this numbered instance doesn't match the subnet's position, remove it
                if instance_num != subnet_idx:
                    helpers.safe_remove_connection(tfdata, subnet, connection)

    return tfdata


def expand_shared_children(
    tfdata: Dict[str, Any],
    parent_pattern: str,
    child_pattern: str,
    skip_if_numbered: bool = True,
) -> Dict[str, Any]:
    """Give each parent group its own copy of a child it shares with siblings.

    A node can only be drawn inside one cluster, so when several group nodes
    point at the same child - three subnets sharing one route table - only the
    first group ends up containing it. The rest are left with no member of
    their own, and a cluster with no members has nothing anchoring it inside
    its parent, so the layout engine drops it anywhere on the canvas. On a real
    landing zone that shows up as subnets floating outside their VNET and
    overlapping each other.

    Cloning the child per parent (child~1, child~2, ...) keeps every group
    populated and correctly nested. This is the same numbered-instance fix the
    codebase applies to count/for_each resources, generalised to any
    parent/child pair so every provider can use it from config.

    Args:
        tfdata: Terraform data dictionary
        parent_pattern: Pattern matching the group nodes (e.g. "azurerm_subnet.")
        child_pattern: Pattern matching the shared child (e.g. "azurerm_route_table.")
        skip_if_numbered: Leave children that are already numbered alone

    Returns:
        Updated tfdata with one numbered child per sharing parent
    """
    graphdict = tfdata["graphdict"]
    parents = [p for p in graphdict if parent_pattern in p]
    children = [c for c in graphdict if child_pattern in c]

    for child in children:
        if skip_if_numbered and "~" in child:
            continue

        owners = sorted(p for p in parents if child in graphdict.get(p, []))
        if len(owners) < 2:
            continue

        for index, owner in enumerate(owners, start=1):
            clone = f"{child}~{index}"
            graphdict[clone] = list(graphdict.get(child, []))
            for view in ("meta_data", "original_metadata"):
                source = tfdata.get(view, {}).get(child)
                if source is not None:
                    tfdata.setdefault(view, {})[clone] = copy.deepcopy(source)
            helpers.safe_remove_connection(tfdata, owner, child)
            if clone not in graphdict[owner]:
                graphdict[owner].append(clone)

        # Anything else still pointing at the original (a route pointing at its
        # route table, say) is moved onto the first clone, otherwise the
        # original survives as an orphan copy sitting outside every group.
        # exactmatch is essential: list_of_parents() otherwise matches on
        # startswith, so the clones we just made (child~2, child~3) read as
        # references to child, and every owner had ~1 appended on top of its
        # own copy - putting ~1 in several clusters at once, which is the very
        # thing this function exists to prevent.
        first_clone = f"{child}~1"
        for referrer in helpers.list_of_parents(graphdict, child, exactmatch=True):
            helpers.safe_remove_connection(tfdata, referrer, child)
            if first_clone not in graphdict.get(referrer, []):
                graphdict[referrer].append(first_clone)

        helpers.delete_node(
            tfdata, child, remove_from_connections=False, delete_meta_data=True
        )

    return tfdata


def create_group_node(
    tfdata: Dict[str, Any],
    group_name: str,
    children: List[str],
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Create a group/container node with children.

    Args:
        tfdata: Terraform data dictionary
        group_name: Name of group node to create
        children: List of child resource names
        metadata: Optional metadata for group

    Returns:
        Updated tfdata with group node
    """
    if group_name not in tfdata["graphdict"]:
        tfdata["graphdict"][group_name] = []
        tfdata["meta_data"][group_name] = metadata or {}

    for child in children:
        if child not in tfdata["graphdict"][group_name]:
            tfdata["graphdict"][group_name].append(child)

    return tfdata


def move_to_parent(
    tfdata: Dict[str, Any],
    resource_pattern: str,
    from_parent_pattern: str,
    to_parent_pattern: str,
) -> Dict[str, Any]:
    """Move resources from one parent to another.

    Args:
        tfdata: Terraform data dictionary
        resource_pattern: Pattern to match resources to move
        from_parent_pattern: Pattern to match source parent
        to_parent_pattern: Pattern to match destination parent

    Returns:
        Updated tfdata with resources moved
    """
    resources = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], resource_pattern
    )
    from_parents = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], from_parent_pattern
    )
    to_parents = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], to_parent_pattern
    )

    if not to_parents:
        return tfdata

    to_parent = to_parents[0]

    for resource in resources:
        for from_parent in from_parents:
            if resource in tfdata["graphdict"].get(from_parent, []):
                helpers.safe_remove_connection(tfdata, from_parent, resource)
                if resource not in tfdata["graphdict"].get(to_parent, []):
                    tfdata["graphdict"].setdefault(to_parent, []).append(resource)

    return tfdata


def move_into_group(
    tfdata: Dict[str, Any],
    resource_pattern: Any,
    group_name: str,
    detach_incoming: bool = False,
    skip_hidden: bool = False,
    entry_patterns: Optional[List[str]] = None,
    shared_patterns: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Draw every resource matching a pattern inside one named box.

    Creates the box (``group_name``, a container type) if the graph does not
    have it, and takes each matching resource out of any other container,
    since a node is drawn in one box only.

    Args:
        tfdata: Terraform data dictionary
        resource_pattern: Type prefix of the resources to move, or a list
            of prefixes
        group_name: The box to draw them in, such as
            ``tv_aws_onprem.corporate_datacenter``
        detach_incoming: Also drop arrows into the moved resources from
            outside the box, keeping those between moved resources and
            those from TerraVision's own nodes (``tv_``), so the box is
            reached through one arrow
        skip_hidden: Leave out resources of hidden types
        entry_patterns: Types a system is entered through, such as a load
            balancer's forwarding rule. When resources linked to different
            ones are not linked to each other they are separate systems, and
            each gets a box: ``group_name``, ``group_name~2`` and so on
        shared_patterns: With entry_patterns, types several systems may use
            (a health check), which do not join them into one

    Returns:
        Updated tfdata with the resources inside the box
    """
    patterns = (
        [resource_pattern] if isinstance(resource_pattern, str) else resource_pattern
    )
    hidden = set(tfdata.get("hidden") or []) if skip_hidden else set()
    resources = [
        r
        for r in tfdata["graphdict"]
        if any(helpers.get_no_module_name(r).startswith(p) for p in patterns)
        and helpers.get_no_module_name(r).split(".")[0] not in hidden
    ]
    if not resources:
        return tfdata
    members = set(resources)
    containers = _group_node_types(tfdata)
    for parent, children in tfdata["graphdict"].items():
        if parent == group_name:
            continue
        is_container = helpers.get_no_module_name(parent).split(".")[0] in containers
        detach = (
            detach_incoming
            and parent not in members
            and not helpers.get_no_module_name(parent).startswith("tv_")
        )
        if not (is_container or detach):
            continue
        for resource in resources:
            if resource in children:
                children.remove(resource)
    systems = [resources]
    if entry_patterns:
        found = _linked_sets(tfdata["graphdict"], resources, shared_patterns or [])
        entries = tuple(entry_patterns)
        entered = [
            any(helpers.get_no_module_name(r).startswith(entries) for r in system)
            for system in found
        ]
        # With one way in, parts the plan does not link to it are still its own
        if sum(entered) > 1:
            systems = found
    for number, system in enumerate(systems, start=1):
        name = group_name if number == 1 else f"{group_name}~{number}"
        tfdata = create_group_node(tfdata, name, system)
    return tfdata


def _linked_sets(
    graph: Dict[str, List[str]], nodes: List[str], shared_patterns: List[str]
) -> List[List[str]]:
    """Split ``nodes`` into sets linked to each other, in either direction.

    Nodes of a shared type do not join sets; each goes with the first set it
    is linked to, as a node is drawn in one box only.
    """

    def is_shared(node: str) -> bool:
        return helpers.get_no_module_name(node).startswith(tuple(shared_patterns))

    members = set(nodes)
    linked: Dict[str, Set[str]] = {node: set() for node in nodes}
    for node in nodes:
        for target in members.intersection(graph[node]):
            linked[node].add(target)
            linked[target].add(node)

    seen: Set[str] = set()
    sets = []
    # Shared nodes last, so one only starts a set when nothing uses it
    for start in sorted(nodes, key=lambda n: (is_shared(n), n)):
        if start in seen:
            continue
        found, queue = [], [start]
        seen.add(start)
        while queue:
            node = queue.pop()
            found.append(node)
            if is_shared(node):
                continue
            for other in sorted(linked[node] - seen):
                seen.add(other)
                queue.append(other)
        sets.append(sorted(found))
    return sets


def _group_node_types(tfdata: Dict[str, Any]) -> List[str]:
    """The container types of the diagram's provider."""
    from modules.config_loader import load_config
    from modules.provider_detector import get_primary_provider_or_default

    provider = get_primary_provider_or_default(tfdata)
    config = load_config(provider)
    return list(getattr(config, f"{provider.upper()}_GROUP_NODES", []))


def delete_nodes(
    tfdata: Dict[str, Any],
    resource_pattern: str,
    remove_from_parents: bool = True,
) -> Dict[str, Any]:
    """Delete nodes from graph.

    Args:
        tfdata: Terraform data dictionary
        resource_pattern: Pattern to match resources to delete
        remove_from_parents: Also remove from parent connections

    Returns:
        Updated tfdata with nodes deleted
    """
    resources = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], resource_pattern
    )

    for resource in list(resources):
        if remove_from_parents:
            parents = helpers.list_of_parents(tfdata["graphdict"], resource)
            for parent in parents:
                helpers.safe_remove_connection(tfdata, parent, resource)

        helpers.delete_node(
            tfdata, resource, remove_from_connections=False, delete_meta_data=True
        )

    return tfdata


def move_to_vpc_parent(
    tfdata: Dict[str, Any],
    resource_pattern: str,
    container_pattern: str = "aws_subnet",
    parent_pattern: str = "aws_vpc",
    through_pattern: str = "aws_az",
) -> Dict[str, Any]:
    """Move resources from subnets up to the network above them.

    For resources that belong to a whole network rather than one subnet,
    such as a Lambda's VPC config or a GCP instance template (regional).
    The defaults are AWS's; other providers name their own boxes.

    Args:
        tfdata: Terraform data dictionary
        resource_pattern: Pattern to match resources to move
        container_pattern: The boxes to move them out of (subnets)
        parent_pattern: The box above to move them into (VPC, GCP region)
        through_pattern: A box that may sit between the two (an AZ box)

    Returns:
        Updated tfdata with resources moved up
    """
    resources = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], resource_pattern
    )

    for resource in resources:
        parents = helpers.list_of_parents(tfdata["graphdict"], resource)
        containers = [p for p in parents if container_pattern in p]

        for container in containers:
            if resource in tfdata["graphdict"].get(container, []):
                helpers.safe_remove_connection(tfdata, container, resource)
                for above in _boxes_above(
                    tfdata, container, parent_pattern, through_pattern
                ):
                    if resource not in tfdata["graphdict"][above]:
                        tfdata["graphdict"][above].append(resource)

    return tfdata


def _boxes_above(
    tfdata: Dict[str, Any], container: str, parent_pattern: str, through_pattern: str
) -> List[str]:
    """The boxes of parent_pattern holding a container, directly or through
    one box of through_pattern.

    Availability zone nodes are inserted by the aws_subnet handler, which runs
    after handlers such as aws_db_subnet_group and aws_lambda_function. At that
    point a subnet's parent is still the VPC itself. Looking only through an AZ
    found nothing, so the resource had been unlinked from its subnet and was
    never attached to the VPC: RDS instances were drawn outside the VPC.
    """
    found: List[str] = []
    for parent in helpers.list_of_parents(tfdata["graphdict"], container):
        if parent_pattern in parent:
            candidates = [parent]
        elif through_pattern and through_pattern in parent:
            candidates = helpers.list_of_parents(tfdata["graphdict"], parent)
        else:
            continue
        found.extend(c for c in candidates if parent_pattern in c and c not in found)
    return found


def redirect_to_security_group(
    tfdata: Dict[str, Any],
    resource_pattern: str,
    network_pattern: str = "aws_vpc.",
    firewall_pattern: str = "aws_security_group",
) -> Dict[str, Any]:
    """Redirect VPC connections to security group if resource has one.

    Args:
        tfdata: Terraform data dictionary
        resource_pattern: Pattern to match resources
        network_pattern: The network box holding the resource
        firewall_pattern: The firewall box to draw it in instead

    Returns:
        Updated tfdata with redirected connections
    """
    resources = helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], resource_pattern
    )
    vpcs = helpers.list_of_dictkeys_containing(tfdata["graphdict"], network_pattern)

    for resource in resources:
        for connection in tfdata["graphdict"].get(resource, []):
            # Check if connection has security group
            sg_parents = helpers.list_of_parents(tfdata["graphdict"], connection)
            security_groups = [p for p in sg_parents if firewall_pattern in p]

            if security_groups:
                # Replace resource with security group in VPC
                for vpc in vpcs:
                    if resource in tfdata["graphdict"].get(vpc, []):
                        helpers.safe_remove_connection(tfdata, vpc, resource)
                        for sg in security_groups:
                            if sg not in tfdata["graphdict"][vpc]:
                                tfdata["graphdict"][vpc].append(sg)

    return tfdata


def _in_other_groups_of_type(tfdata: Dict[str, Any], group_name: str) -> set:
    """Resources inside groups of the same type as group_name, but not in it.

    group_name's type (``aws_group``, ``azurerm_group``) is the generic box
    users declare logical groups with. When an automatic grouping runs, any
    other group of that type already in the graph came from an annotation,
    so its members are the user's choice and must not be regrouped.
    """
    group_type = helpers.get_no_module_name(group_name).split(".")[0]
    members = set()
    for node, children in tfdata["graphdict"].items():
        if node == group_name:
            continue
        if helpers.get_no_module_name(node).split(".")[0] == group_type:
            members.update(children)
    return members


def group_shared_services(
    tfdata: Dict[str, Any],
    service_patterns: List[str],
    group_name: str = "aws_group.shared_services",
    always_include: str = "aws_iam_group.of_services",
    skip_contained: bool = False,
    minimum: int = 1,
) -> Dict[str, Any]:
    """Group shared services into a shared services group.

    Args:
        tfdata: Terraform data dictionary
        service_patterns: List of patterns to match shared services
        group_name: Name of the shared services group
        always_include: Node added to the group whether or not it exists in the
            plan. Defaults to the AWS IAM node the AWS handlers expect; other
            providers pass "" so an AWS node does not appear on their diagrams.
        skip_contained: Leave out resources already drawn inside another box
            (a subnet, security group or VPC), so no node sits in two boxes.
        minimum: Fewest matches worth a box; below it nothing is grouped.

    Returns:
        Updated tfdata with shared services grouped
    """
    # A resource the user already put in a group of this kind (a logical
    # group from terravision.yml) stays there: user groups take precedence
    grouped = _in_other_groups_of_type(tfdata, group_name)
    if skip_contained:
        box_types = set(_group_node_types(tfdata))
        grouped |= {
            child
            for parent, children in tfdata["graphdict"].items()
            if parent != group_name
            and helpers.get_no_module_name(parent).split(".")[0] in box_types
            for child in children
        }
    matches = [
        node
        for node in sorted(tfdata["graphdict"].keys())
        if any(pattern in node for pattern in service_patterns) and node not in grouped
    ]
    # An empty box is worse than no box, and creating one unconditionally puts
    # a stray node in every diagram whether or not it has shared services
    if len(matches) < minimum and not always_include:
        return tfdata
    if not matches and not always_include:
        return tfdata

    if group_name not in tfdata["graphdict"]:
        tfdata["graphdict"][group_name] = []
        tfdata["meta_data"][group_name] = {}

    for node in matches:
        if node not in tfdata["graphdict"][group_name]:
            tfdata["graphdict"][group_name].append(node)

    # Replace consolidated nodes with their consolidated names
    updated_services = []
    for service in tfdata["graphdict"][group_name]:
        consolidated = helpers.consolidated_node_check(service, tfdata)
        if consolidated and "cluster" not in service:
            if consolidated not in updated_services:
                updated_services.append(consolidated)
        else:
            if service not in updated_services:
                updated_services.append(service)

    tfdata["graphdict"][group_name] = updated_services

    if always_include and always_include not in tfdata["graphdict"][group_name]:
        tfdata["graphdict"][group_name].append(always_include)

    return tfdata


def _in_any_box(tfdata: Dict[str, Any], box_types: set, skip: str = "") -> set:
    """Resources drawn inside a box, or that will be.

    Handlers run before reverse_relations, so a resource in a subnet may
    still point at the subnet (from its subnet_id) rather than be listed by
    it: both directions count. Grouping such a resource as well drew it in
    two boxes.
    """

    def is_box(node: str) -> bool:
        return (
            node != skip and helpers.get_no_module_name(node).split(".")[0] in box_types
        )

    inside = set()
    for node, links in tfdata["graphdict"].items():
        if is_box(node):
            inside.update(links)
        elif any(is_box(link) for link in links):
            inside.add(node)
    return inside


def _types_with_many(
    tfdata: Dict[str, Any], group_prefix: str, minimum: int
) -> List[str]:
    """Resource types with at least `minimum` drawn icons outside any box.

    Resources inside a box (a subnet, a VPC, a logical group) stay where
    they are: one node cannot be drawn in two boxes. Hidden types, boxes and
    TerraVision's own pseudo-nodes are not counted.
    """
    box_types = set(_group_node_types(tfdata)) | {group_prefix}
    hidden = set(tfdata.get("hidden") or [])
    contained = _in_any_box(tfdata, box_types)
    counts: Dict[str, int] = {}
    for node in tfdata["graphdict"]:
        node_type = helpers.get_no_module_name(node).split(".")[0]
        if (
            node in contained
            or node_type in box_types
            or node_type in hidden
            or node_type.startswith("tv_")
        ):
            continue
        counts[node_type] = counts.get(node_type, 0) + 1
    return sorted(t for t, n in counts.items() if n >= minimum)


def auto_group_by_type(
    tfdata: Dict[str, Any],
    resource_types: List[str],
    threshold: int = 3,
    any_type_minimum: int = 0,
    group_prefix: str = "aws_group",
) -> Dict[str, Any]:
    """Group resources of the same type into a box when there are many of them.

    The full diagram never hides a resource because there are many of its
    kind (constitution IV, QR-007): a box per repeated type keeps it
    readable, and drawing.py joins boxes with one line instead of a line per
    resource. Types in `resource_types` are boxed from `threshold` icons;
    with `any_type_minimum`, any other type with that many icons outside a
    box is boxed too. Only resources outside any box are grouped, into a
    ``<group_prefix>.<type>`` container that renders as a dashed cluster.

    Args:
        tfdata: Terraform data dictionary
        resource_types: Resource type prefixes to consider for grouping
        threshold: Minimum count of a listed type to trigger grouping
        any_type_minimum: Minimum count for any other type (0: off)
        group_prefix: The provider's logical group type

    Returns:
        Updated tfdata with auto-generated group nodes
    """
    rules = [(t, threshold) for t in resource_types]
    if any_type_minimum:
        rules += [
            (t, any_type_minimum)
            for t in _types_with_many(tfdata, group_prefix, any_type_minimum)
            if t not in resource_types
        ]
    box_types = set(_group_node_types(tfdata)) | {group_prefix}
    for resource_type, minimum in rules:
        group_name = f"{group_prefix}.{resource_type}"
        # Resources already in a box stay there: a subnet or VPC says where
        # they run, and a logical group from terravision.yml is the user's
        # choice. Moving them, or moving the whole box into the network one
        # member sits in, drew every member inside that network.
        contained = _in_any_box(tfdata, box_types, skip=group_name)
        resources = [
            r
            for r in helpers.list_of_dictkeys_containing(
                tfdata["graphdict"], resource_type
            )
            if helpers.get_no_module_name(r).split(".")[0] == resource_type
            and r not in contained
        ]
        if len(resources) < minimum:
            continue

        tfdata = create_group_node(tfdata, group_name, resources)
        tfdata.setdefault("auto_grouped_resources", set()).update(resources)

    return tfdata


def link_via_shared_child(
    tfdata: Dict[str, Any],
    source_pattern: str,
    target_pattern: str,
    remove_intermediate: bool = True,
) -> Dict[str, Any]:
    """Create direct links when an intermediate node connects to source and target connects to that intermediate.

    Detects pattern: intermediate → source, target → intermediate
    Then creates: source → target

    Example: If node X connects to CloudFront, and ALB connects to node X,
             creates CloudFront → ALB

    Args:
        tfdata: Terraform data dictionary
        source_pattern: Pattern to match source resources (receives incoming from intermediate)
        target_pattern: Pattern to match target resources (connects to intermediate)
        remove_intermediate: Whether to remove intermediate connections and clean up

    Returns:
        Updated tfdata with direct links
    """
    group_types = _group_node_types(tfdata)
    graphdict = tfdata["graphdict"]
    sources = sorted([s for s in graphdict.keys() if source_pattern in s])
    targets = sorted([s for s in graphdict.keys() if target_pattern in s])

    # For each node, check if it connects to source and target connects to it
    for node in sorted(graphdict.keys()):
        connections = graphdict[node]

        for source in sources:
            if source in connections:  # node → source
                for target in targets:
                    # Check if target connects to node (target → node)
                    if node in graphdict.get(target, []):
                        # Create direct source → target link
                        if target not in graphdict[source]:
                            graphdict[source].append(target)

                        if remove_intermediate:
                            # Remove source from intermediate node
                            helpers.safe_remove_connection(tfdata, node, source)

                            # Remove target from non-group parents
                            target_parents = helpers.list_of_parents(graphdict, target)
                            for parent in target_parents:
                                parent_type = helpers.get_no_module_name(parent).split(
                                    "."
                                )[0]
                                if parent_type not in group_types:
                                    helpers.safe_remove_connection(
                                        tfdata, parent, target
                                    )

    return tfdata


def link_via_common_connection(
    tfdata: Dict[str, Any],
    source_pattern: str,
    target_pattern: str,
    remove_shared_connection: bool = False,
) -> Dict[str, Any]:
    """Create direct links when source and target both connect TO the same node.

    Detects pattern: source → shared, target → shared
    Then creates: source → target

    Example: API Gateway → lambda_permission, Lambda → lambda_permission
             becomes API Gateway → Lambda

    Args:
        tfdata: Terraform data dictionary
        source_pattern: Pattern to match source resources (e.g., "aws_api_gateway")
        target_pattern: Pattern to match target resources (e.g., "aws_lambda_function")
        remove_shared_connection: Whether to remove the shared connection from source

    Returns:
        Updated tfdata with direct links via common connections
    """
    graphdict = tfdata["graphdict"]
    sources = sorted([s for s in graphdict.keys() if source_pattern in s])
    targets = sorted([s for s in graphdict.keys() if target_pattern in s])

    # Find common connections: nodes that both source and target connect TO
    for source in sources:
        source_connections = set(graphdict.get(source, []))
        for target in targets:
            if source == target:
                continue
            target_connections = set(graphdict.get(target, []))
            # Find nodes that both source and target connect to
            shared_connections = source_connections & target_connections
            if shared_connections:
                # Both connect to same node - create source → target link
                if target not in graphdict[source]:
                    graphdict[source].append(target)

                if remove_shared_connection:
                    # Remove shared connections from source
                    for conn in shared_connections:
                        helpers.safe_remove_connection(tfdata, source, conn)

    return tfdata


def link_by_metadata_pattern(
    tfdata: Dict[str, Any],
    source_pattern: str,
    target_resource: str,
    metadata_key: str,
    metadata_value_pattern: str,
) -> Dict[str, Any]:
    """Create links when source metadata contains pattern.

    Args:
        tfdata: Terraform data dictionary
        source_pattern: Pattern to match source resources
        target_resource: Target resource to link to
        metadata_key: Metadata key to check
        metadata_value_pattern: Pattern to search for in metadata value

    Returns:
        Updated tfdata with metadata-based links
    """
    sources = sorted([s for s in tfdata["graphdict"].keys() if source_pattern in s])

    for source in sources:
        metadata = tfdata["meta_data"].get(source, {})
        metadata_value = str(metadata.get(metadata_key, ""))

        if metadata_value_pattern in metadata_value:
            if target_resource not in tfdata["graphdict"][source]:
                tfdata["graphdict"][source].append(target_resource)

    return tfdata


def create_transitive_links(
    tfdata: Dict[str, Any],
    source_pattern: str,
    intermediate_pattern: str,
    target_pattern: str,
    remove_intermediate: bool = True,
) -> Dict[str, Any]:
    """Create transitive links: a→b→c becomes a→c.

    Args:
        tfdata: Terraform data dictionary
        source_pattern: Pattern to match source resources
        intermediate_pattern: Pattern to match intermediate resources
        target_pattern: Pattern to match target resources
        remove_intermediate: Whether to remove intermediate node and connections

    Returns:
        Updated tfdata with transitive links created
    """
    graphdict = tfdata["graphdict"]
    sources = sorted([s for s in graphdict.keys() if source_pattern in s])
    intermediates = sorted([s for s in graphdict.keys() if intermediate_pattern in s])
    targets = sorted([s for s in graphdict.keys() if target_pattern in s])

    for source in sources:
        for intermediate in intermediates:
            if intermediate in graphdict.get(source, []):
                for target in targets:
                    # a→b→a would fold into a self-link, which means nothing
                    if target == source:
                        continue
                    if target in graphdict.get(intermediate, []):
                        # Create direct source → target link
                        if target not in graphdict[source]:
                            graphdict[source].append(target)

                        if remove_intermediate:
                            # Remove intermediate from source
                            helpers.safe_remove_connection(tfdata, source, intermediate)
                            # Remove intermediate node entirely
                            helpers.delete_node(
                                tfdata,
                                intermediate,
                                remove_from_connections=False,
                                delete_meta_data=True,
                            )

    return tfdata


def link_peers_via_intermediary(
    tfdata: Dict[str, Any],
    intermediary_pattern: str,
    source_pattern: str,
    target_pattern: str,
    remove_intermediary: bool = True,
) -> Dict[str, Any]:
    """Link peer resources that share an intermediary: intermediate→peer1 + intermediate→peer2 becomes peer1→peer2.

    Use case: Event source mappings, queue policies, and other configuration resources
    that logically connect two peers but shouldn't appear in diagrams.

    Pattern:
        Before: intermediate → source, intermediate → target
        After: source → target (intermediate removed)

    Args:
        tfdata: Terraform data dictionary
        intermediary_pattern: Pattern to match intermediary resources (e.g., "aws_lambda_event_source_mapping")
        source_pattern: Pattern to match source peer resources (e.g., "aws_sqs_queue")
        target_pattern: Pattern to match target peer resources (e.g., "aws_lambda_function")
        remove_intermediary: Whether to remove intermediary node (default: True)

    Returns:
        Updated tfdata with peer links created and intermediary optionally removed
    """
    graphdict = tfdata["graphdict"]
    intermediaries = sorted([s for s in graphdict.keys() if intermediary_pattern in s])

    for intermediary in list(intermediaries):
        intermediary_connections = graphdict.get(intermediary, [])

        if not intermediary_connections:
            continue

        # Find source and target peers in intermediary's connections
        sources = [c for c in intermediary_connections if source_pattern in c]
        targets = [c for c in intermediary_connections if target_pattern in c]

        # Only process if we have BOTH sources and targets
        if not (sources and targets):
            continue

        # Create direct links from each source to each target
        for source in sources:
            for target in targets:
                if source in graphdict:
                    if target not in graphdict[source]:
                        graphdict[source].append(target)
                else:
                    graphdict[source] = [target]

        # Remove intermediary node if requested (only if we created links)
        if remove_intermediary:
            # Remove the intermediary node itself
            helpers.delete_node(
                tfdata,
                intermediary,
                remove_from_connections=False,
                delete_meta_data=True,
            )

            # Clean up dangling references to the deleted intermediary from all other nodes
            for node in list(graphdict.keys()):
                helpers.safe_remove_connection(tfdata, node, intermediary)

    return tfdata


def _copy_for_parents(
    tfdata: Dict[str, Any], name: str, child_parents: List[str], parents: List[str]
) -> str:
    """Return the copy of intermediate node ``name`` that belongs to ``child_parents``.

    The generated name says only what the box is (availability zone
    us-east-1a), not whose it is, so two VPCs with subnets in the same zone
    shared one zone box, drawn inside both VPCs at once. Each parent gets its
    own numbered copy instead (``~2``, ``~3``), like load balancers and NAT
    gateways get one per subnet; the label comes from the name before the
    ``~``, so every copy reads the same.
    """
    graphdict = tfdata["graphdict"]
    if not child_parents or name not in graphdict:
        return name
    base = name.split("~")[0]
    copies = [n for n in graphdict if n.split("~")[0] == base]
    wanted = set(child_parents)
    for candidate in [name] + sorted(c for c in copies if c != name):
        owners = {p for p in parents if candidate in graphdict.get(p, [])}
        if not owners or owners == wanted:
            return candidate
    numbers = [
        int(c.split("~")[1]) for c in copies if "~" in c and c.split("~")[1].isdigit()
    ]
    return f"{base}~{max(numbers, default=1) + 1}"


def insert_intermediate_node(
    tfdata: Dict[str, Any],
    parent_pattern: str,
    child_pattern: str,
    intermediate_node_generator: Callable[[str, Dict[str, Any]], Optional[str]],
    create_if_missing: bool = True,
    one_per_parent: bool = False,
    plan_metadata_keys: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Insert intermediate nodes between parents and children.

    Transforms: parent→child into parent→intermediate→child

    Args:
        tfdata: Terraform data dictionary
        parent_pattern: Pattern to match parent resources
        child_pattern: Pattern to match child resources
        intermediate_node_generator: Function that generates intermediate node name
                                     from child resource and its metadata, or
                                     None to leave that child where it is
        create_if_missing: Create intermediate node if it doesn't exist
        one_per_parent: Give each parent its own numbered copy of an
            intermediate node another parent already has (see
            _copy_for_parents), instead of sharing one
        plan_metadata_keys: Attributes to copy from each child's plan
            metadata (original_metadata) into meta_data first, so the
            generator can read values the HCL view lacks, such as a
            subnet's resolved availability zone or region

    Returns:
        Updated tfdata with intermediate nodes inserted
    """
    parents = helpers.list_of_dictkeys_containing(tfdata["graphdict"], parent_pattern)
    children = helpers.list_of_dictkeys_containing(tfdata["graphdict"], child_pattern)

    for child in children:
        child_parents = [p for p in parents if child in tfdata["graphdict"].get(p, [])]

        if plan_metadata_keys:
            originals = tfdata.get("original_metadata") or {}
            # A copy TerraVision numbered itself has only its original's plan
            plan = originals.get(child) or originals.get(child.split("~")[0]) or {}
            target = tfdata["meta_data"].setdefault(child, {})
            for key in plan_metadata_keys:
                if key in plan:
                    target[key] = plan[key]

        # Generate intermediate node name
        child_metadata = tfdata["meta_data"].get(child, {})
        intermediate = intermediate_node_generator(child, child_metadata)
        if not intermediate:
            continue
        if one_per_parent:
            intermediate = _copy_for_parents(
                tfdata, intermediate, child_parents, parents
            )

        # Create intermediate node if needed
        if create_if_missing and intermediate not in tfdata["graphdict"]:
            tfdata["graphdict"][intermediate] = []
            # Copy metadata but exclude count-related attributes that would trigger numbering
            intermediate_metadata = copy.deepcopy(child_metadata)
            # Remove attributes that trigger create_multiple_resources
            for attr in ["count", "desired_count", "max_capacity", "for_each"]:
                intermediate_metadata.pop(attr, None)
            tfdata["meta_data"][intermediate] = intermediate_metadata

        # Rewire connections: parent→child becomes parent→intermediate→child
        for parent in child_parents:
            # Remove direct parent→child link
            helpers.safe_remove_connection(tfdata, parent, child)

            # Add parent→intermediate link
            if intermediate not in tfdata["graphdict"].get(parent, []):
                tfdata["graphdict"].setdefault(parent, []).append(intermediate)

        # Add intermediate→child link
        if child not in tfdata["graphdict"][intermediate]:
            tfdata["graphdict"][intermediate].append(child)

    return tfdata


def bidirectional_link(
    tfdata: Dict[str, Any],
    source_pattern: str,
    target_pattern: str,
    cleanup_reverse: bool = False,
) -> Dict[str, Any]:
    """Create bidirectional links between resources.

    Args:
        tfdata: Terraform data dictionary
        source_pattern: Pattern to match source resources
        target_pattern: Pattern to match target resources
        cleanup_reverse: Remove target→source links after creating source→target

    Returns:
        Updated tfdata with bidirectional links
    """
    sources = helpers.list_of_dictkeys_containing(tfdata["graphdict"], source_pattern)
    targets = helpers.list_of_dictkeys_containing(tfdata["graphdict"], target_pattern)

    for source in sources:
        for target in targets:
            # Create source→target link
            if target not in tfdata["graphdict"].get(source, []):
                tfdata["graphdict"][source].append(target)

            # Optionally clean up reverse link
            if cleanup_reverse:
                helpers.safe_remove_connection(tfdata, target, source)

    return tfdata


def apply_transformation_pipeline(
    tfdata: Dict[str, Any],
    transformations: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Apply a sequence of transformations from configuration.

    Transformers are automatically discovered by name from this module's globals.
    The operation name in config must match the transformer function name exactly.

    Function parameters ending in '_function' or '_generator' are automatically
    resolved from string names to actual function references from handler modules.

    Args:
        tfdata: Terraform data dictionary
        transformations: List of transformation configs with 'operation' and 'params' keys
                        (params ending in _function or _generator are auto-resolved)

    Returns:
        Updated tfdata after all transformations

    Example:
        transformations = [
            {"operation": "expand_to_numbered_instances", "params": {...}},
            {"operation": "insert_intermediate_node", "params": {
                "intermediate_node_generator": "generate_az_node_name"  # Auto-resolved
            }},
        ]
    """
    for transform_config in transformations:
        operation = transform_config.get("operation")
        params = transform_config.get(
            "params", {}
        ).copy()  # Copy to avoid modifying original

        # Resolve function name strings to actual function references
        # Any parameter ending in _function or _generator is expected to be callable
        import modules.resource_handlers_aws as handlers_aws
        import modules.resource_handlers_gcp as handlers_gcp
        import modules.resource_handlers_azure as handlers_azure

        for param_name, param_value in params.items():
            if isinstance(param_value, str) and (
                param_name.endswith("_function") or param_name.endswith("_generator")
            ):
                # Try to find the function in handler modules
                if hasattr(handlers_aws, param_value):
                    params[param_name] = getattr(handlers_aws, param_value)
                elif hasattr(handlers_gcp, param_value):
                    params[param_name] = getattr(handlers_gcp, param_value)
                elif hasattr(handlers_azure, param_value):
                    params[param_name] = getattr(handlers_azure, param_value)
                else:
                    raise ValueError(
                        f"Could not resolve function '{param_value}' for parameter '{param_name}'. "
                        f"Make sure the function exists in one of the handler modules."
                    )

        # Dynamically look up transformer function by name
        # Operation name must match function name exactly
        transformer_func = globals().get(operation)

        if transformer_func and callable(transformer_func):
            tfdata = transformer_func(tfdata, **params)
        else:
            raise ValueError(
                f"Unknown transformer operation: '{operation}'. "
                f"Make sure the operation name matches a transformer function in resource_transformers.py"
            )

    return tfdata
