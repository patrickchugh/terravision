"""Generic resource transformation operations for All Cloud providers.

Provides reusable building blocks for mutating tfdata['graphdict'] to create
professional cloud architecture diagrams. Each transformer is a pure function
that can be composed via configuration.
"""

from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple
import copy
import re
import modules.helpers as helpers


def _boxes_named_or_matched(
    tfdata: Dict[str, Any], boxes: List[str], references: List[Any]
) -> List[str]:
    """The boxes (subnets) a resource's references say it is in.

    By the addresses the source names first: on a first deploy no subnet has
    an id yet, and matching by id would put a resource for the private
    subnets in the public ones too (issue #342). By id otherwise, where an
    id not known yet ("known after apply", a bool True) matches anything.
    """
    named = helpers.nodes_named_by(boxes, references)
    if named:
        return named
    matched = []
    for box in boxes:
        box_id = tfdata["meta_data"].get(box, {}).get("id", "")
        box_id = box_id if isinstance(box_id, str) else ""
        if any(box_id in str(reference) for reference in references):
            matched.append(box)
    return sorted(matched)


def _reference_list(metadata: Dict[str, Any], key: str) -> List[Any]:
    """An attribute's references as a list; empty when only known after apply."""
    value = metadata.get(key, [])
    if isinstance(value, str):
        return [value]
    return value if isinstance(value, list) else []


def _point_at_copies(
    graph: Dict[str, List[str]], node: str, copies: List[str], skip: List[str]
) -> None:
    """Point everything linked to a node at all of its copies instead."""
    for source, targets in graph.items():
        if node in targets and source not in skip:
            index = targets.index(node)
            targets[index : index + 1] = [c for c in copies if c not in targets]


def _number_children(
    tfdata: Dict[str, Any], parent: str, copies: List[str], patterns: List[str]
) -> None:
    """Give each copy of ``parent`` its own copies of the children it links to.

    Anything else using such a child (a role a launch template needs) is
    linked to every copy of it.
    """
    graph = tfdata["graphdict"]
    children = [c for p in patterns for c in graph[parent] if p in c]
    for child in children:
        numbered = number_node(tfdata, child, len(copies), keep_plan=False)
        for copied, own in zip(copies, numbered):
            helpers.safe_remove_connection(tfdata, copied, child)
            graph[copied].append(own)
        _point_at_copies(graph, child, numbered, skip=[parent])
        helpers.delete_node(tfdata, child, remove_from_connections=False)


def _keep_own_copies(
    tfdata: Dict[str, Any], parent_pattern: str, placed: Set[str]
) -> None:
    """Leave in each subnet only the numbered copy that matches its position.

    Otherwise subnet_a could hold both resource~1 and resource~2. Copies just
    placed by expand_to_numbered_instances are already in the right one.
    """
    graph = tfdata["graphdict"]
    boxes = sorted(helpers.list_of_dictkeys_containing(graph, parent_pattern))
    for position, box in enumerate(boxes, start=1):
        for child in list(graph.get(box, [])):
            number = re.search(r".~(\d+)$", child)
            if number and child not in placed and int(number.group(1)) != position:
                helpers.safe_remove_connection(tfdata, box, child)


def _boxes_for(
    tfdata: Dict[str, Any], boxes: List[str], references: List[str], default_name: str
) -> List[str]:
    """The boxes a resource belongs in: those it refers to, else by name."""
    if references or not default_name:
        return _boxes_named_or_matched(tfdata, boxes, references)
    return sorted(b for b in boxes if default_name in b.lower())


def expand_to_numbered_instances(
    tfdata: Dict[str, Any],
    resource_pattern: str,
    subnet_key: str = "subnet_ids",
    skip_if_numbered: bool = True,
    inherit_connections: bool = True,
    parent_pattern: str = "aws_subnet",
    default_parent_name: str = "",
    numbered_children: Optional[List[str]] = None,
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
        numbered_children: Patterns of linked resources each instance gets its
                        own copy of, such as an autoscaling group's launch template

    Returns:
        Updated tfdata with numbered instances
    """
    graph = tfdata["graphdict"]
    boxes = helpers.list_of_dictkeys_containing(graph, parent_pattern)
    placed: Set[str] = set()

    for resource in helpers.list_of_dictkeys_containing(graph, resource_pattern):
        if skip_if_numbered and "~" in resource:
            continue
        references = _reference_list(tfdata["meta_data"].get(resource, {}), subnet_key)
        inside = _boxes_for(tfdata, boxes, references, default_parent_name)
        if len(inside) == 1 and resource not in graph[inside[0]]:
            graph[inside[0]].append(resource)
        if len(inside) < 2:
            continue

        copies = number_node(
            tfdata,
            resource,
            len(inside),
            keep_links=inherit_connections,
            keep_plan=False,
        )
        placed.update(copies)
        _disconnect(tfdata, boxes, resource)
        for box, numbered in zip(inside, copies):
            graph[box].append(numbered)
        if numbered_children:
            _number_children(tfdata, resource, copies, numbered_children)
        # Anything else pointing at a real instance (an EKS cluster, an IAM
        # role) would be left pointing at a deleted node, which draws no
        # arrow at all. Visual-only copies are matched to their callers
        # later, per subnet
        if inherit_connections:
            _point_at_copies(graph, resource, copies, skip=boxes)
        helpers.delete_node(
            tfdata, resource, remove_from_connections=False, delete_meta_data=True
        )

    _keep_own_copies(tfdata, parent_pattern, placed)
    return tfdata


def copy_node(
    tfdata: Dict[str, Any],
    node: str,
    name: str,
    keep_links: bool = True,
    keep_plan: bool = True,
) -> str:
    """Create a copy of a node, with its links and metadata.

    Without ``keep_plan`` the copy has no plan metadata of its own, and is
    labelled and looked up as the original it was numbered from.
    """
    graph = tfdata["graphdict"]
    graph[name] = list(graph.get(node, [])) if keep_links else []
    tfdata["meta_data"][name] = copy.deepcopy(tfdata["meta_data"].get(node, {}))
    plan = tfdata.get("original_metadata") or {}
    if keep_plan and node in plan:
        plan[name] = copy.deepcopy(plan[node])
    return name


def number_node(
    tfdata: Dict[str, Any], node: str, count: int, **options: bool
) -> List[str]:
    """Create ``count`` numbered copies of a node, and return their names.

    ``options`` are those of copy_node().
    """
    return [
        copy_node(tfdata, node, f"{node}~{i}", **options) for i in range(1, count + 1)
    ]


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
    graph = tfdata["graphdict"]
    parents = [p for p in graph if parent_pattern in p]

    children = [
        c for c in graph if child_pattern in c and not (skip_if_numbered and "~" in c)
    ]
    for child in children:
        owners = sorted(p for p in parents if child in graph[p])
        if len(owners) < 2:
            continue
        clones = number_node(tfdata, child, len(owners))
        for owner, clone in zip(owners, clones):
            helpers.safe_remove_connection(tfdata, owner, child)
            graph[owner].append(clone)
        # Anything else still pointing at the original (a route pointing at its
        # route table, say) is moved onto the first clone, otherwise the
        # original survives as an orphan copy sitting outside every group.
        for referrer, links in graph.items():
            moved = helpers.safe_remove_connection(tfdata, referrer, child)
            if moved and clones[0] not in links:
                links.append(clones[0])
        helpers.delete_node(
            tfdata, child, remove_from_connections=False, delete_meta_data=True
        )
    return tfdata


def _provider_regions(
    tfdata: Dict[str, Any], provider: str
) -> Tuple[Dict[str, str], str]:
    """Each alias of a provider and its region, and the default region.

    The default is the region of the provider block without an alias, which
    resources with no ``provider`` argument use. Regions written as variables
    or expressions are skipped.
    """
    aliases: Dict[str, str] = {}
    default = ""
    blocks = [
        config
        for provider_list in (tfdata.get("all_provider") or {}).values()
        for block in provider_list
        for name, config in block.items()
        if name == provider and isinstance(config, dict)
    ]
    for config in blocks:
        region = config.get("region")
        if not isinstance(region, str) or "${" in region or not region:
            continue
        if config.get("alias"):
            aliases[config["alias"]] = region
        else:
            default = default or region
    return aliases, default


def _resource_region(config: Any, aliases: Dict[str, str], default: str) -> str:
    """The region a resource is created in, from its provider argument."""
    provider_ref = config.get("provider", "") if isinstance(config, dict) else ""
    if not provider_ref:
        return default
    clean = str(provider_ref).replace("${", "").replace("}", "")
    return aliases.get(clean.partition(".")[2], "")


def _source_blocks(
    tfdata: Dict[str, Any], resource_type: str
) -> Iterator[Tuple[str, Any]]:
    """The name and settings of each resource block of a type in the code."""
    for resource_list in (tfdata.get("all_resource") or {}).values():
        for resource in resource_list:
            yield from (resource.get(resource_type) or {}).items()


def group_by_provider_region(
    tfdata: Dict[str, Any],
    resource_type: str,
    region_type: str,
    use_default_region: bool = True,
    companion_types: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Draw each resource of a type in a box for its region, when they span regions.

    A resource's region is that of the provider configuration it names
    (``provider = aws.dr``). Nothing is boxed while every resource is in the
    same region, and one whose region cannot be told (a variable, or a
    module's resource) is left where it is.

    Args:
        tfdata: Terraform data dictionary
        resource_type: The type to box, such as "aws_vpc"
        region_type: The type of the region boxes, such as "tv_aws_region"
        use_default_region: Count resources that name no provider as being in
            the default provider's region; otherwise leave them out
        companion_types: Types drawn beside a resource of the same name, such
            as the "aws_s3_bucket_versioning" of a bucket

    Returns:
        Updated tfdata with the region boxes
    """
    graph = tfdata["graphdict"]
    aliases, default = _provider_regions(tfdata, resource_type.split("_")[0])
    default = default if use_default_region else ""
    regions: Dict[str, str] = {}
    for name, config in _source_blocks(tfdata, resource_type):
        region = _resource_region(config, aliases, default)
        if region and f"{resource_type}.{name}" in graph:
            regions[name] = region
    if len(set(regions.values())) < 2:
        return tfdata
    for name, region in regions.items():
        members = [f"{t}.{name}" for t in [resource_type, *(companion_types or [])]]
        create_group_node(
            tfdata,
            f"{region_type}.{region}",
            [m for m in members if m in graph],
            {"region": region},
        )
    return tfdata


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


def attribute_value(node: str, key: str, tfdata: Dict[str, Any]) -> str:
    """A single attribute value, preferring the plan-resolved one."""
    for view in ("original_metadata", "meta_data"):
        value = _metadata_of(node, tfdata, view).get(key)
        if value and isinstance(value, str):
            return value
    return ""


def attribute_text(node: str, key: str, tfdata: Dict[str, Any]) -> str:
    """Both views of an attribute joined into one searchable haystack.

    meta_data holds what the HCL says (``${azurerm_network_interface.x.id}``)
    while original_metadata holds what the plan resolved (a full ARM id). Which
    one is present depends on how the plan was produced, so search both.
    Use attribute_value() when you need the attribute itself.
    """
    views = (
        _metadata_of(node, tfdata, "meta_data").get(key, ""),
        _metadata_of(node, tfdata, "original_metadata").get(key, ""),
    )
    return " ".join(str(v) for v in views if v)


def reference_names_node(node: str, reference: str, tfdata: Dict[str, Any]) -> bool:
    """True when *reference* points at *node*.

    A reference is either an HCL expression or a resolved cloud id, and
    neither ever carries the ``~N`` suffix terravision appends to count
    instances. So a plain substring test against the graph key silently fails
    for every counted resource:

        node in graph :  azurerm_network_interface.fw01-eth1-0[0]~1
        reference     :  ${azurerm_network_interface.fw01-eth1-0[0].id}

    That is why only the one NIC without a count ever got its NSG badge. The
    suffix is stripped here so every caller matches consistently; the deployed
    name is tried last, for references that resolved to an id.
    """
    if not reference:
        return False
    reference = str(reference)
    base = node.split("~")[0]
    if base in reference or base.split(".", 1)[-1] in reference:
        return True
    deployed_name = attribute_value(node, "name", tfdata)
    return bool(deployed_name) and deployed_name in reference


def _box_holding_most(
    graph: Dict[str, List[str]], boxes: List[str], members: List[str]
) -> Optional[str]:
    """The box that directly holds the most of ``members``, if any holds one."""
    held = {box: sum(m in graph[box] for m in members) for box in boxes}
    best = max(held, key=lambda box: held[box], default=None)
    return best if best and held[best] else None


def _of_type(nodes: Iterable[str], wanted: str) -> List[str]:
    """The nodes of one Terraform type, in any module."""
    return [n for n in nodes if helpers.get_no_module_name(n).split(".")[0] == wanted]


def _disconnect(tfdata: Dict[str, Any], origins: Iterable[str], node: str) -> None:
    """Remove the links to a node from each of some others."""
    for origin in origins:
        helpers.safe_remove_connection(tfdata, origin, node)


def place_by_reference(
    tfdata: Dict[str, Any],
    child_patterns: List[str],
    attribute: str,
    parent_type: str,
    beside_type: str = "",
    shared_parent_type: str = "",
    only_parent: bool = False,
) -> Dict[str, Any]:
    """Draw resources in the box that one of their attributes refers to.

    For containment Terraform states as a value (``virtual_network_name =
    "hub"``), which makes no link in its graph. The reference may be an
    expression or a deployed name or id.

    Args:
        tfdata: Terraform data dictionary
        child_patterns: Patterns of the resources to place
        attribute: Their attribute that holds the reference
        parent_type: Type of the boxes to place them in
        beside_type: The attribute refers to resources of this type instead,
            and the child goes in the box that holds them: a VM in the subnet
            of its network interface
        shared_parent_type: With beside_type, where a child goes whose
            references lead to more than one box: a firewall with an
            interface in three subnets goes in the network holding them
        only_parent: Take the child out of boxes and lists of other types

    Returns:
        Updated tfdata with the resources in their boxes
    """
    graph = tfdata["graphdict"]
    parents = _of_type(graph, parent_type)
    shared = _of_type(graph, shared_parent_type)
    # What a reference to each box names: the box, or what it holds
    anchors = {
        parent: _of_type(graph[parent], beside_type) if beside_type else [parent]
        for parent in parents
    }
    children = [n for p in child_patterns for n in graph if p in n]
    for child in children:
        reference = attribute_text(child, attribute, tfdata)
        inside = [
            parent
            for parent in parents
            if any(reference_names_node(a, reference, tfdata) for a in anchors[parent])
        ]
        if len(inside) > 1 and shared_parent_type:
            # A diagram nests strictly: no single one of them is right
            above = _box_holding_most(graph, shared, inside)
            inside = [above] if above else []
        for parent in [p for p in inside if child not in graph[p]]:
            graph[parent].append(child)
        if inside and only_parent:
            _disconnect(tfdata, [n for n in graph if n not in parents], child)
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


def _separate_systems(
    graph: Dict[str, List[str]],
    resources: List[str],
    entry_patterns: List[str],
    shared_patterns: List[str],
) -> List[List[str]]:
    """Split resources into systems, when more than one has its own way in.

    With one way in, parts the plan does not link to it are still its own.
    """
    if not entry_patterns:
        return [resources]
    found = _linked_sets(graph, resources, shared_patterns)
    entries = tuple(entry_patterns)
    entered = [
        any(helpers.get_no_module_name(r).startswith(entries) for r in system)
        for system in found
    ]
    return found if sum(entered) > 1 else [resources]


def _boxes_and_callers(
    graph: Dict[str, List[str]], resources: List[str], callers: bool
) -> Set[str]:
    """Every box and, with *callers*, every other resource outside *resources*.

    TerraVision's own nodes (tv_...) are not callers: they keep their links.
    """
    boxes = {n for n in graph if helpers.is_group(n)}
    if not callers:
        return boxes
    return boxes | {
        n
        for n in graph
        if n not in resources and not helpers.get_no_module_name(n).startswith("tv_")
    }


def move_into_group(
    tfdata: Dict[str, Any],
    resource_pattern: Any,
    group_name: str,
    detach_incoming: bool = False,
    skip_hidden: bool = False,
    entry_patterns: Optional[List[str]] = None,
    shared_patterns: Optional[List[str]] = None,
    minimum: int = 1,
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
        minimum: Fewest resources worth a box. 1 suits a box that says where
            something runs (a datacentre, a directory); 2 a box that only
            groups.

    Returns:
        Updated tfdata with the resources inside the box
    """
    graph = tfdata["graphdict"]
    patterns = (
        (resource_pattern,)
        if isinstance(resource_pattern, str)
        else tuple(resource_pattern)
    )
    hidden = set(tfdata.get("hidden") or []) if skip_hidden else set()
    resources = [
        r
        for r in graph
        if helpers.get_no_module_name(r).startswith(patterns)
        and helpers.get_no_module_name(r).split(".")[0] not in hidden
    ]
    systems = [
        system
        for system in _separate_systems(
            graph, resources, entry_patterns or [], shared_patterns or []
        )
        if len(system) >= minimum
    ]
    resources = [r for r in resources if any(r in system for system in systems)]
    if not resources:
        return tfdata

    # Everything that stops holding, or pointing at, what is moved
    losing = _boxes_and_callers(graph, resources, detach_incoming) - {group_name}
    for resource in resources:
        _disconnect(tfdata, losing, resource)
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
        holders = helpers.containers_of(tfdata["graphdict"], resource)
        for container in [box for box in holders if container_pattern in box]:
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
    for parent in helpers.containers_of(tfdata["graphdict"], container):
        if parent_pattern in parent:
            candidates = [parent]
        elif through_pattern and through_pattern in parent:
            candidates = helpers.containers_of(tfdata["graphdict"], parent)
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
    graph = tfdata["graphdict"]
    networks = helpers.list_of_dictkeys_containing(graph, network_pattern)
    for resource in helpers.list_of_dictkeys_containing(graph, resource_pattern):
        for linked in graph[resource]:
            firewalls = [
                p
                for p in helpers.list_of_parents(graph, linked)
                if firewall_pattern in p
            ]
            if not firewalls:
                continue
            # Replace resource with security group in VPC
            for network in networks:
                if helpers.safe_remove_connection(tfdata, network, resource):
                    graph[network].extend(
                        f for f in firewalls if f not in graph[network]
                    )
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


def _ungrouped_matches(
    tfdata: Dict[str, Any], patterns: List[str], group_name: str, skip_contained: bool
) -> List[str]:
    """The resources matching a pattern that are free to go in a group."""
    graph = tfdata["graphdict"]
    # A resource the user already put in a group of this kind (a logical
    # group from terravision.yml) stays there: user groups take precedence
    grouped = _in_other_groups_of_type(tfdata, group_name)
    if skip_contained:
        for box in graph:
            if box != group_name:
                grouped.update(helpers.children_of(graph, box))
    return [
        node
        for node in sorted(graph)
        if any(pattern in node for pattern in patterns) and node not in grouped
    ]


def group_shared_services(
    tfdata: Dict[str, Any],
    service_patterns: List[str],
    group_name: str = "aws_group.shared_services",
    always_include: str = "",
    skip_contained: bool = False,
    minimum: int = 2,
    only_with: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Group shared services into a shared services group.

    Args:
        tfdata: Terraform data dictionary
        service_patterns: List of patterns to match shared services
        group_name: Name of the shared services group
        always_include: Node added to the group although no Terraform resource
            stands for it: a service every system on that cloud uses. One that
            terravision.yml removes is not drawn.
        skip_contained: Leave out resources already drawn inside another box
            (a subnet, security group or VPC), so no node sits in two boxes.
        minimum: Fewest icons worth a box; below it nothing is grouped. A box
            around a single icon only adds clutter.
        only_with: Group only when a resource of one of these types is among
            the matches: an AI account alone is not an agent platform.

    Returns:
        Updated tfdata with shared services grouped
    """
    graph = tfdata["graphdict"]
    matches = _ungrouped_matches(tfdata, service_patterns, group_name, skip_contained)
    if only_with and not any(p in node for p in only_with for node in matches):
        return tfdata
    if always_include in ((tfdata.get("annotations") or {}).get("remove") or []):
        always_include = ""

    def drawn_as(service: str) -> str:
        """The consolidated name a service is drawn under, or its own."""
        consolidated = helpers.consolidated_node_check(service, tfdata)
        return consolidated if consolidated and "cluster" not in service else service

    members = [*graph.get(group_name, []), *matches]
    services = [drawn_as(service) for service in members]
    if always_include:
        services.append(always_include)
    services = list(dict.fromkeys(services))
    if len(services) < minimum and group_name not in graph:
        # No box, but the node that is always drawn still is
        if always_include:
            graph.setdefault(always_include, [])
        return tfdata
    create_group_node(tfdata, group_name, matches)
    graph[group_name] = services
    return tfdata


def _in_any_box(tfdata: Dict[str, Any], skip: str = "") -> set:
    """Resources drawn inside a box, or that will be.

    Handlers run before reverse_relations, so a resource in a subnet may
    still point at the subnet (from its subnet_id) rather than be listed by
    it: both directions count. Grouping such a resource as well drew it in
    two boxes.
    """

    def is_box(node: str) -> bool:
        return node != skip and helpers.is_group(node)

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
    contained = _in_any_box(tfdata)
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
    for resource_type, minimum in rules:
        group_name = f"{group_prefix}.{resource_type}"
        # Resources already in a box stay there: a subnet or VPC says where
        # they run, and a logical group from terravision.yml is the user's
        # choice. Moving them, or moving the whole box into the network one
        # member sits in, drew every member inside that network.
        contained = _in_any_box(tfdata, skip=group_name)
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
    graph = tfdata["graphdict"]
    sources = sorted(n for n in graph if source_pattern in n)
    targets = sorted(n for n in graph if target_pattern in n)
    not_boxes = [n for n in graph if not helpers.is_group(n)]
    for node in sorted(graph):
        for source in [s for s in sources if s in graph[node]]:
            for target in [t for t in targets if node in graph[t]]:
                if target not in graph[source]:
                    graph[source].append(target)
                if remove_intermediate:
                    helpers.safe_remove_connection(tfdata, node, source)
                    # Out of everything but the boxes it is drawn in
                    _disconnect(tfdata, not_boxes, target)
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
    graph = tfdata["graphdict"]
    sources = sorted(n for n in graph if source_pattern in n)
    targets = sorted(n for n in graph if target_pattern in n)
    for source in sources:
        links = set(graph[source])
        for target in [t for t in targets if t != source]:
            shared = links.intersection(graph[target])
            if not shared:
                continue
            if target not in graph[source]:
                graph[source].append(target)
            for node in shared if remove_shared_connection else ():
                helpers.safe_remove_connection(tfdata, source, node)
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
            (after the first link made through it)

    Returns:
        Updated tfdata with transitive links created
    """
    graph = tfdata["graphdict"]
    sources = sorted(n for n in graph if source_pattern in n)
    intermediates = sorted(n for n in graph if intermediate_pattern in n)
    for source in sources:
        for intermediate in intermediates:
            if intermediate not in graph.get(source, []):
                continue
            # a→b→a would fold into a self-link, which means nothing
            targets = sorted(
                t
                for t in set(graph.get(intermediate, []))
                if target_pattern in t and t != source and t in graph
            )
            if remove_intermediate and targets:
                targets = targets[:1]
                helpers.safe_remove_connection(tfdata, source, intermediate)
                helpers.delete_node(
                    tfdata,
                    intermediate,
                    remove_from_connections=False,
                    delete_meta_data=True,
                )
            graph[source].extend(t for t in targets if t not in graph[source])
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
    graph = tfdata["graphdict"]
    for intermediary in sorted(n for n in graph if intermediary_pattern in n):
        linked = graph.get(intermediary, [])
        sources = [n for n in linked if source_pattern in n]
        targets = [n for n in linked if target_pattern in n]
        # Only process if we have BOTH sources and targets
        if not (sources and targets):
            continue
        for source in sources:
            links = graph.setdefault(source, [])
            links.extend(t for t in targets if t not in links)
        if remove_intermediary:
            helpers.delete_node(tfdata, intermediary, delete_meta_data=True)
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


def _add_plan_values(tfdata: Dict[str, Any], node: str, keys: List[str]) -> None:
    """Copy attributes from a node's plan metadata into meta_data."""
    originals = tfdata.get("original_metadata") or {}
    # A copy TerraVision numbered itself has only its original's plan
    plan = originals.get(node) or originals.get(node.split("~")[0]) or {}
    metadata = tfdata["meta_data"].setdefault(node, {})
    metadata.update({key: plan[key] for key in keys if key in plan})


def _rewire_through(
    tfdata: Dict[str, Any], parents: List[str], middle: str, child: str
) -> None:
    """parent → child becomes parent → middle → child."""
    graph = tfdata["graphdict"]
    for parent in parents:
        helpers.safe_remove_connection(tfdata, parent, child)
        if middle not in graph[parent]:
            graph[parent].append(middle)
    if child not in graph[middle]:
        graph[middle].append(child)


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
    graph = tfdata["graphdict"]
    parents = helpers.list_of_dictkeys_containing(graph, parent_pattern)

    for child in helpers.list_of_dictkeys_containing(graph, child_pattern):
        child_parents = [p for p in parents if child in graph[p]]
        if plan_metadata_keys:
            _add_plan_values(tfdata, child, plan_metadata_keys)
        child_metadata = tfdata["meta_data"].get(child, {})
        intermediate = intermediate_node_generator(child, child_metadata)
        if not intermediate:
            continue
        if one_per_parent:
            intermediate = _copy_for_parents(
                tfdata, intermediate, child_parents, parents
            )
        if create_if_missing and intermediate not in graph:
            # Without the attributes create_multiple_resources numbers by
            counted = ("count", "desired_count", "max_capacity", "for_each")
            metadata = {k: v for k, v in child_metadata.items() if k not in counted}
            create_group_node(tfdata, intermediate, [], copy.deepcopy(metadata))
        _rewire_through(tfdata, child_parents, intermediate, child)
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


# A reference to a resource inside an attribute: azurerm_key_vault.kv in
# "${azurerm_key_vault.kv.id}", with any module.<name>. prefix it carries
_REFERENCE = re.compile(
    r"(?:module\.[\w-]+\.)*(?:aws|azurerm|azuread|google)_\w+\.[\w-]+"
)


def _source_value(node: str, attribute: str, tfdata: Dict[str, Any]) -> str:
    """An attribute as the Terraform source writes it.

    The plan often knows a role assignment's principal_id and scope only
    after apply, but the source still says which resources they come from:
    principal_id = azurerm_user_assigned_identity.app.principal_id.
    """
    base = helpers.get_no_module_name(node).split("~")[0]
    resource_type, _, name = base.partition(".")
    name = name.split("[")[0]
    for found, body in _source_blocks(tfdata, resource_type):
        if found == name and isinstance(body, dict):
            return str(body.get(attribute, ""))
    return ""


def _referenced_nodes(node: str, attribute: str, tfdata: Dict[str, Any]) -> List[str]:
    """Graph nodes that one of node's attributes refers to."""
    text = " ".join(
        (
            attribute_text(node, attribute, tfdata),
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


def _grant_label(grant: str, link: Dict[str, Any], tfdata: Dict[str, Any]) -> str:
    """What a grant allows: its role's name, or the link's fixed label."""
    label = attribute_value(grant, link.get("label_attribute", ""), tfdata)
    if not label and link.get("label_reference"):
        # A custom role: name it after the resource that defines it
        roles = _referenced_nodes(grant, link["label_reference"], tfdata)
        label = attribute_value(roles[0], "name", tfdata) if roles else ""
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


def draw_grants(tfdata: Dict[str, Any], grants: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Draw each grant as a dashed, labelled arrow instead of a node.

    A role assignment says that a principal (a managed identity, a service
    account, a group, or a resource's own identity) may use something with a
    role. Drawn as a node its name is noise, so instead:

        azurerm_role_assignment.read_secrets
            principal_id         = azurerm_user_assigned_identity.app.principal_id
            scope                = azurerm_key_vault.secrets.id
            role_definition_name = "Key Vault Secrets User"

    becomes the arrow azurerm_user_assigned_identity.app ->
    azurerm_key_vault.secrets labelled "Key Vault Secrets User". The arrow is
    recorded in the origin's meta_data["permission_edges"], which drawing.py
    reads to draw it dashed and to let it into the Shared Services box. The
    grant itself is then removed from the graph.

    Args:
        tfdata: Terraform data dictionary
        grants: One entry per grant type: its resource_type, the attributes
            that refer to each end (from_attribute, to_attribute), and a
            label_attribute, a label_reference (the resource that names a
            custom role) or a fixed label. With keep_unmatched, a grant with
            an end that is not in the diagram (allUsers) stays a node

    Returns:
        Updated tfdata with grants drawn as arrows
    """

    def ends(grant: str, attribute: str) -> List[str]:
        """What a grant's attribute refers to; a box cannot be an arrow's end."""
        nodes = _referenced_nodes(grant, attribute, tfdata)
        return [n for n in nodes if not helpers.is_group(n)]

    for link in grants:
        for grant in _of_type(list(tfdata["graphdict"]), link["resource_type"]):
            label = _grant_label(grant, link, tfdata)
            pairs = [
                (source, target)
                for source in ends(grant, link["from_attribute"])
                for target in ends(grant, link["to_attribute"])
            ]
            if not pairs and link.get("keep_unmatched"):
                continue
            for source, target in pairs:
                _add_permission_link(tfdata, source, target, label)
            helpers.delete_node(tfdata, grant)
    return tfdata


def _between(tfdata: Dict[str, Any], node: str) -> List[str]:
    """What a node is linked with by an arrow, in either direction."""
    graph = tfdata["graphdict"]
    others = dict.fromkeys([*graph[node], *(n for n in graph if node in graph[n])])
    return [n for n in others if n in graph and n != node and not helpers.is_group(n)]


def _users_by_node(tfdata: Dict[str, Any]) -> Dict[str, Set[str]]:
    """What refers to each node in the Terraform code, by the names drawn.

    Several resources can be drawn as one: a log group and the subscription
    filter that sends its logs on are both the CloudWatch icon.
    """

    def drawn(name: str) -> str:
        merged = helpers.consolidated_node_check(name, tfdata)
        return merged if merged and name not in tfdata["graphdict"] else name

    users: Dict[str, Set[str]] = {}
    for node, referring in tfdata.get("original_graphdict", {}).items():
        users.setdefault(drawn(node), set()).update(drawn(n) for n in referring)
    return users


def point_along_references(
    tfdata: Dict[str, Any],
    resource_patterns: List[str],
    parent_attributes: Optional[List[str]] = None,
    only_with: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Point arrows from a resource to what it uses, and only that way.

    Terraform's graph points from a resource to those that refer to it, and
    the reference scan adds the opposite, so the two are drawn with an arrow
    at both ends. Arrow lists by type (FORCED_ORIGIN) cannot settle it when
    an agent is called by one container app and calls another.

    Args:
        tfdata: Terraform data dictionary
        resource_patterns: What the types of the resources start with
        parent_attributes: Attributes that name what a resource is part of,
            as a model deployment is of its account: there the arrow points
            from the whole to the part
        only_with: What the types at the other end start with, when arrows
            to the rest are right as they are: a Firehose stream refers to
            its role and its source too, which point at it

    Returns:
        Updated tfdata with one arrow between each pair
    """
    graph = tfdata["graphdict"]
    users = _users_by_node(tfdata)

    def is_part(part: str, whole: str) -> bool:
        return any(
            reference_names_node(whole, attribute_text(part, attribute, tfdata), tfdata)
            for attribute in parent_attributes or []
        )

    def settle(origin: str, target: str) -> None:
        helpers.safe_remove_connection(tfdata, target, origin)
        if target not in graph[origin]:
            graph[origin].append(target)

    def of_type(nodes: Iterable[str], patterns: List[str]) -> List[str]:
        starts = tuple(patterns)
        return [n for n in nodes if helpers.get_no_module_name(n).startswith(starts)]

    for node in of_type(graph, resource_patterns):
        for other in of_type(_between(tfdata, node), only_with or [""]):
            uses_it = node in users.get(other, [])
            if is_part(other, node) or (uses_it and not is_part(node, other)):
                settle(node, other)
            elif is_part(node, other) or other in users.get(node, []):
                settle(other, node)
    return tfdata


def _resolve_functions(params: Dict[str, Any]) -> Dict[str, Any]:
    """Params with the names of handler functions replaced by the functions."""
    import modules.resource_handlers_aws as handlers_aws
    import modules.resource_handlers_gcp as handlers_gcp
    import modules.resource_handlers_azure as handlers_azure

    resolved = dict(params)
    for name, value in params.items():
        if not isinstance(value, str) or not name.endswith(("_function", "_generator")):
            continue
        for module in (handlers_aws, handlers_gcp, handlers_azure):
            if hasattr(module, value):
                resolved[name] = getattr(module, value)
                break
        else:
            raise ValueError(
                f"Could not resolve function '{value}' for parameter '{name}'. "
                f"Make sure the function exists in one of the handler modules."
            )
    return resolved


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
    for step in transformations:
        operation = step.get("operation")
        transformer = globals().get(operation)
        if not callable(transformer):
            raise ValueError(
                f"Unknown transformer operation: '{operation}'. "
                f"Make sure the operation name matches a transformer function in resource_transformers.py"
            )
        tfdata = transformer(tfdata, **_resolve_functions(step.get("params", {})))
    return tfdata
