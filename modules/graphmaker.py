"""Graph maker module for TerraVision.

This module constructs the resource dependency graph from parsed Terraform data.
It handles relationship detection, node consolidation, resource variants, and
multiple resource instances (count/for_each). The graph structure is used for
diagram generation.
"""

import copy
import functools
import importlib
import ipaddress
from typing import (
    Any,
    Callable,
    Dict,
    Generator,
    List,
    Optional,
    Set,
    Tuple,
    Union,
)
import re
import click
import modules.config_loader as config_loader
import modules.helpers as helpers
import modules.resource_handlers as resource_handlers
from modules.provider_detector import get_primary_provider_or_default
from modules.resource_transformers import apply_transformation_pipeline


def extract_resource_references(attribute_value: Any, pattern: str) -> List[str]:
    """Extract resource references from attribute value using regex pattern.

    Args:
        attribute_value: The attribute value (list, string, etc.)
        pattern: Regex pattern to extract references

    Returns:
        List of extracted resource references
    """
    references = []

    if isinstance(attribute_value, list):
        for item in attribute_value:
            references.extend(extract_resource_references(item, pattern))
    elif isinstance(attribute_value, dict):
        # Nested blocks: vpc_settings { subnet_ids = [...] }, or a dynamic
        # block whose for_each lists the subnets
        for item in attribute_value.values():
            references.extend(extract_resource_references(item, pattern))
    elif isinstance(attribute_value, str):
        matches = re.findall(pattern, attribute_value)
        references.extend(matches)

    return references


def _count_references(
    attribute_value: Any, pattern: str, graphdict: Optional[Dict[str, Any]]
) -> int:
    """How many resources an attribute refers to.

    Each reference counts once, except a splat over a counted resource
    (``aws_subnet.private[*].id``), which counts as that resource's number
    of instances in the graph (``aws_subnet.private[0]``, ``[1]``...).
    """
    if isinstance(attribute_value, (list, dict)):
        items = (
            attribute_value.values()
            if isinstance(attribute_value, dict)
            else attribute_value
        )
        return sum(_count_references(item, pattern, graphdict) for item in items)
    if not isinstance(attribute_value, str):
        return 0
    total = 0
    for match in re.finditer(pattern, attribute_value):
        rest = attribute_value[match.end(1) :]
        if graphdict and (rest.startswith("[*]") or rest.startswith(".*")):
            total += max(_instance_count(match.group(1), graphdict), 1)
        else:
            total += 1
    # A for expression over a counted resource refers to each of its
    # instances: [for s in aws_subnet.private : s.id] (issue #313)
    if pattern.startswith(r"\$\{"):
        loop = _FOR_IN + pattern[len(r"\$\{") :]
        for match in re.finditer(loop, attribute_value):
            total += max(_instance_count(match.group(1), graphdict or {}), 1)
    return total


_FOR_IN = r"for\s+\w+(?:\s*,\s*\w+)?\s+in\s+(?:values\()?"


def _instance_count(resource: str, graphdict: Dict[str, Any]) -> int:
    """Number of instances of a counted resource in the graph."""
    prefix = resource + "["
    return len(
        {
            node.split("~")[0]
            for node in graphdict
            if helpers.get_no_module_name(node).startswith(prefix)
        }
    )


def _unnumbered_nodes_named(graphdict: Dict[str, Any], resource: str) -> List[str]:
    """Nodes with this name, in any module, that are not numbered copies."""
    return [
        node
        for node in graphdict
        if "~" not in node
        and (node == resource or helpers.get_no_module_name(node) == resource)
    ]


def find_matching_node_in_graphdict(
    original_resource: str,
    graphdict: Dict[str, List[str]],
    provider_config: Dict[str, Any],
) -> List[str]:
    """Find matching nodes in graphdict after consolidation.

    Handles resource renaming during consolidation (e.g., aws_lb.main -> aws_alb.elb).

    Args:
        original_resource: Original resource name from all_resource
        graphdict: Current graphdict (post-consolidation)
        provider_config: Provider-specific configuration

    Returns:
        List of matching node names in graphdict
    """
    # A resource still under its own name is that node alone: matching by
    # type would number every attachment when one of them spans subnets
    exact = _unnumbered_nodes_named(graphdict, original_resource)
    if exact:
        return exact

    matching_nodes = []
    resource_type = original_resource.split(".")[0]

    # Get list of resource types that might be consolidated together
    # For AWS: aws_lb, aws_alb, aws_nlb are often consolidated
    consolidated_types = provider_config.get("resource_types", [resource_type])

    for node in graphdict.keys():
        if "~" in node:  # Skip already-numbered nodes
            continue

        node_type = node.split(".")[0]

        # Check if node type matches or is a consolidated variant
        if node_type == resource_type or node_type in consolidated_types:
            matching_nodes.append(node)

    return matching_nodes


def _resources_named_by(attribute_value: Any, pattern: str) -> Set[str]:
    """Every resource an attribute names, one by one or in a for expression."""
    text = str(attribute_value)
    found = set(re.findall(pattern, text))
    if pattern.startswith(r"\$\{"):
        found |= set(re.findall(_FOR_IN + pattern[len(r"\$\{") :], text))
    return found


def _associated_references(
    instance_data: Dict[str, Any], pattern: Dict[str, Any]
) -> List[str]:
    """Resources to number along with an instance, such as its security groups."""
    references: List[str] = []
    for attribute in pattern["also_expand_attributes"]:
        value = instance_data.get(attribute)
        if value:
            references += extract_resource_references(
                value, pattern["resource_pattern"]
            )
    return references


def _check_instance_for_multi_refs(
    instance_data: Dict[str, Any],
    pattern: Dict[str, Any],
    resource_key: str,
    resources_to_expand: Dict[str, tuple],
    graphdict: Optional[Dict[str, Any]] = None,
    subnet_refs: Optional[Dict[str, Set[str]]] = None,
) -> None:
    """Check a resource instance for multi-reference trigger attributes.

    If trigger attributes contain multiple references, marks the resource
    for expansion and collects associated resources.

    Args:
        instance_data: The resource instance attributes
        pattern: The matching multi-instance pattern config
        resource_key: Fully qualified resource key (type.name)
        resources_to_expand: Dict to update with discovered expansions (mutated)
    """
    for trigger_attr in pattern["trigger_attributes"]:
        attr_value = instance_data.get(trigger_attr)
        if not attr_value:
            continue

        count = _count_references(attr_value, pattern["resource_pattern"], graphdict)
        if count <= 1:
            continue
        if subnet_refs is not None and pattern.get("link_referenced_instances"):
            subnet_refs.setdefault(resource_key, set()).update(
                _resources_named_by(attr_value, pattern["resource_pattern"])
            )

        _, associated = resources_to_expand.setdefault(resource_key, (count, set()))
        associated.update(_associated_references(instance_data, pattern))


def _resource_instances(
    all_resource: Dict[str, Any],
) -> Generator[Tuple[str, Dict[str, Any]], None, None]:
    """Each resource type with its instances by name, block by block."""
    for resources in all_resource.values():
        if not isinstance(resources, list):
            continue
        for resource_block in resources:
            for resource_type, instances in resource_block.items():
                if isinstance(instances, dict):
                    yield resource_type, instances


def _scan_resources_for_patterns(
    all_resource: Dict[str, Any],
    patterns: List[Dict[str, Any]],
    graphdict: Optional[Dict[str, Any]] = None,
    subnet_refs: Optional[Dict[str, Set[str]]] = None,
) -> Dict[str, tuple]:
    """Scan all Terraform resources for multi-instance patterns.

    Args:
        all_resource: Dict of terraform file -> resource blocks
        patterns: List of multi-instance pattern configurations
        graphdict: The graph, to count the instances a splat refers to

    Returns:
        Dict mapping resource_key -> (count, set_of_associated_resources)
    """
    resources_to_expand: Dict[str, tuple[int, Set[str]]] = {}
    if subnet_refs is None:
        subnet_refs = {}

    for resource_type, instances in _resource_instances(all_resource):
        for pattern in patterns:
            if resource_type not in pattern["resource_types"]:
                continue
            for instance_name, instance_data in instances.items():
                # Inside a module the name is already the full address
                # (module.x.<type>.<name>), which is the node's own name
                # (issue #313)
                resource_key = (
                    instance_name
                    if instance_name.startswith("module.")
                    else f"{resource_type}.{instance_name}"
                )
                _check_instance_for_multi_refs(
                    instance_data,
                    pattern,
                    resource_key,
                    resources_to_expand,
                    graphdict,
                    subnet_refs,
                )

    return resources_to_expand


def _set_missing_count(meta_data: Dict[str, Any], node: str, count: int) -> None:
    """Give a node a count, unless it has one already."""
    metadata = meta_data.setdefault(node, {})
    if not metadata.get("count"):
        metadata["count"] = count


def _type_and_name(address: str) -> Tuple[str, str]:
    """The first two parts of an address, the second empty if there is none."""
    parts = address.split(".")
    return parts[0], parts[1] if len(parts) > 1 else ""


def _one_holds_the_other(first: str, second: str) -> bool:
    """Whether either text contains the other."""
    return first in second or second in first


def _find_associated_node(
    assoc_resource: str,
    graphdict: Dict[str, Any],
    meta_data: Dict[str, Any],
    count: int,
) -> None:
    """Find and set count for a single associated resource in the graph.

    Args:
        assoc_resource: The associated resource reference to find
        graphdict: The graph dictionary
        meta_data: Resource metadata (mutated to set count)
        count: The count to set
    """
    assoc_type, assoc_base = _type_and_name(assoc_resource)
    if not assoc_base:
        return

    for node in graphdict.keys():
        if "~" in node:
            continue
        node_type, node_base = _type_and_name(node)
        same_name = helpers.is_or_copies(node_base, assoc_base.split("[")[0])
        if same_name and _one_holds_the_other(assoc_type, node_type):
            _set_missing_count(meta_data, node, count)


def _apply_counts_to_graph(
    resources_to_expand: Dict[str, tuple],
    patterns: List[Dict[str, Any]],
    graphdict: Dict[str, Any],
    meta_data: Dict[str, Any],
) -> None:
    """Apply detected counts to graph nodes and their associated resources.

    Args:
        resources_to_expand: Dict mapping resource_key -> (count, associated_set)
        patterns: Multi-instance pattern configurations
        graphdict: The graph dictionary
        meta_data: Resource metadata (mutated to set counts)
    """
    for resource_key, (count, associated_resources) in resources_to_expand.items():
        resource_type = resource_key.split(".")[0]

        matching_pattern = next(
            (p for p in patterns if resource_type in p["resource_types"]), {}
        )

        matching_nodes = find_matching_node_in_graphdict(
            resource_key, graphdict, matching_pattern
        )

        for node in matching_nodes:
            _set_missing_count(meta_data, node, count)

        for assoc_resource in associated_resources:
            _find_associated_node(assoc_resource, graphdict, meta_data, count)


def _indexed_instances(graphdict: Dict[str, Any], module: str, ref: str) -> List[str]:
    """The nodes ``ref[...]`` of one module that are not numbered yet."""
    return [
        n
        for n in graphdict
        if n.startswith(module + ref + "[")
        and helpers.get_no_module_name(n).startswith(ref + "[")
        and "~" not in n
    ]


def _link_subnets_to_spanning_resources(
    graphdict: Dict[str, Any], subnet_refs: Dict[str, Set[str]]
) -> None:
    """Link each subnet a multi-subnet resource names to that resource.

    The plan links a resource to the subnets it names only when it names
    them one by one. Through a for expression or a splat
    (``[for s in aws_subnet.app : s.id]``) Terraform records a dependency on
    the subnet resource as a whole, so the copies of the resource found no
    subnet to sit in (issue #313).
    """
    for resource, refs in subnet_refs.items():
        for node in _unnumbered_nodes_named(graphdict, resource):
            module = node[: len(node) - len(helpers.get_no_module_name(node))]
            for ref in refs:
                instances = _indexed_instances(graphdict, module, ref)
                if any(node in graphdict[i] for i in instances):
                    continue
                for instance in instances:
                    graphdict[instance].append(node)


def detect_and_set_counts(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Detect multi-instance resources and set synthetic count attributes.

    Uses configuration-driven patterns to detect resources across all cloud providers
    that should be expanded into numbered instances.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with count attributes set for detected resources
    """
    primary_provider = get_primary_provider_or_default(tfdata)
    config = _get_provider_config(tfdata)
    pattern_attr = f"{primary_provider.upper()}_MULTI_INSTANCE_PATTERNS"
    patterns = getattr(config, pattern_attr, [])

    if not patterns:
        return tfdata

    subnet_refs: Dict[str, Set[str]] = {}
    resources_to_expand = _scan_resources_for_patterns(
        tfdata.get("all_resource", {}),
        patterns,
        tfdata.get("graphdict", {}),
        subnet_refs,
    )
    _link_subnets_to_spanning_resources(tfdata.get("graphdict", {}), subnet_refs)

    _apply_counts_to_graph(
        resources_to_expand,
        patterns,
        tfdata.get("graphdict", {}),
        tfdata.get("meta_data", {}),
    )

    return tfdata


def _get_provider_config(tfdata: Dict[str, Any]):
    """Get provider-specific configuration based on tfdata.

    Args:
        tfdata: Terraform data dictionary with provider_detection

    Returns:
        Provider-specific config module
    """
    provider = get_primary_provider_or_default(tfdata)
    return config_loader.load_config(provider)


@functools.lru_cache(maxsize=None)
def _types_on_any_cloud(name: str) -> Tuple[str, ...]:
    """A ``<PROVIDER>_<name>`` list from every provider's config, joined.

    For what a resource type is, whichever provider it belongs to: a plan can
    hold several providers' resources, and each type names its own. Keeps
    provider types out of this module (constitution CO-003).
    """
    found: List[str] = []
    for provider in ("aws", "azure", "gcp"):
        config = config_loader.load_config(provider)
        found += getattr(config, f"{provider.upper()}_{name}", [])
    return tuple(found)


def _is_type(node: str, name: str) -> bool:
    """Whether the node's type starts with one of the types listed as ``name``."""
    return helpers.get_no_module_name(node).startswith(_types_on_any_cloud(name))


def _node_type(node: str) -> str:
    """A node's resource type, without its module and name."""
    return helpers.get_no_module_name(node).split(".")[0]


def _box_types(tfdata: Dict[str, Any]) -> Set[str]:
    """The container types drawn as boxes in this diagram: the main provider's.

    helpers.is_group() knows every provider's containers. In a plan that mixes
    providers the others' are drawn as icons, so they are not boxes here.
    """
    return set(_load_config_constants(tfdata).get("GROUP_NODES", []))


def _load_config_constants(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Load provider-specific configuration constants.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Dictionary with provider-specific constants
    """
    config = _get_provider_config(tfdata)
    provider = get_primary_provider_or_default(tfdata)
    provider_upper = provider.upper()

    # Load all constants from config that match provider prefix
    constants = {}
    for attr_name in dir(config):
        if attr_name.startswith(f"{provider_upper}_") and not attr_name.startswith("_"):
            # Remove provider prefix from key name
            key_name = attr_name.replace(f"{provider_upper}_", "")
            constants[key_name] = getattr(config, attr_name)

    return constants


def _turn_around(tfdata: Dict[str, Any], node: str, target: str) -> None:
    """Make an arrow from ``node`` to ``target`` point the other way."""
    graph = tfdata["graphdict"]
    if not graph.get(target):
        graph[target] = list()
    if node not in graph[target]:
        graph[target].append(node)
    helpers.safe_remove_connection(tfdata, node, target)


def _first_prefix(name: str, prefixes: List[str]) -> Optional[int]:
    """The position of the first prefix ``name`` starts with, or None."""
    for position, prefix in enumerate(prefixes):
        if name.startswith(prefix):
            return position
    return None


def _annotated_forward(
    node: str, target: str, auto_annotations: List[Dict[str, Any]]
) -> bool:
    """Whether an auto annotation drew this arrow, from a VM to its logs, say."""
    return any(
        node.startswith(kind) and rule["arrow"] == "forward" and target in rule["link"]
        for entry in auto_annotations
        for kind, rule in entry.items()
    )


def _unsettled(tfdata: Dict[str, Any], node: str, targets: List[str]) -> List[str]:
    """The targets whose arrow no handler has already pointed the right way.

    FORCED_DEST and FORCED_ORIGIN are for the links Terraform makes.
    """
    meta = tfdata.get("meta_data", {}).get(node) or {}
    settled = meta.get("settled_arrows") or []
    return [t for t in targets if helpers.remove_numbered_suffix(t) not in settled]


def _starts_at_target(
    node: str, target: str, forced_origin: List[str], auto_annotated: str
) -> bool:
    """Whether the arrow from ``node`` to ``target`` should start at ``target``.

    When both are forced origins, the one listed first is the origin.
    """
    target_rank = _first_prefix(helpers.get_no_module_name(target), forced_origin)
    if target_rank is None or _node_type(node) in auto_annotated:
        return False
    # Synthetic grouping nodes (tv_ prefix) are TerraVision-generated
    # hierarchy nodes that should contain their children
    if node.startswith("tv_"):
        return False
    node_rank = _first_prefix(node, forced_origin)
    return node_rank is None or target_rank > node_rank


def reverse_relations(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Reverse connection directions for specific resource types.

    Adjusts arrow directions in the graph based on FORCED_DEST and FORCED_ORIGIN
    configuration to ensure logical flow in the diagram.

    Args:
        tfdata: Terraform data dictionary with graphdict

    Returns:
        Updated tfdata with reversed connections
    """
    # Load provider-specific constants
    constants = _load_config_constants(tfdata)
    FORCED_DEST = constants["FORCED_DEST"]
    FORCED_ORIGIN = constants["FORCED_ORIGIN"]
    # Types named in an auto annotation keep the arrows it drew, unless the
    # entry asks to follow FORCED_ORIGIN like any other resource
    auto_annotated = str(
        [
            entry
            for entry in constants["AUTO_ANNOTATIONS"]
            if not any(
                isinstance(rule, dict) and rule.get("follow_forced_origin")
                for rule in entry.values()
            )
        ]
    )

    box_types = _box_types(tfdata)

    for n, connections in dict(tfdata["graphdict"]).items():
        node = helpers.get_no_module_name(n)
        # A container's list holds what is drawn inside it, not arrows, so
        # there is no direction to correct. Reversing it would pull a forced
        # origin (a state machine, say) out of a group the user put it in.
        if _node_type(n) in box_types:
            continue
        reverse_dest = _first_prefix(node, FORCED_DEST) is not None

        for c in _unsettled(tfdata, n, connections):
            if reverse_dest and not _annotated_forward(
                node, c, constants["AUTO_ANNOTATIONS"]
            ):
                _turn_around(tfdata, n, c)
            if _starts_at_target(node, c, FORCED_ORIGIN, auto_annotated):
                _turn_around(tfdata, n, c)

    return tfdata


def _find_implied_connections(
    param: str, nodes: List[str], IMPLIED_CONNECTIONS: Dict
) -> List[str]:
    """Find implied connections based on keywords.

    Args:
        param: Parameter value to search for keywords
        nodes: List of all resource nodes
        IMPLIED_CONNECTIONS: Dictionary of implied connection keywords

    Returns:
        List of matching resource names from implied connections
    """
    matching = []
    # Check for implied connections based on keywords
    found_connection = list({s for s in IMPLIED_CONNECTIONS.keys() if s in str(param)})
    if found_connection:
        for n in nodes:
            if helpers.get_no_module_name(n).startswith(
                IMPLIED_CONNECTIONS[found_connection[0]]
            ):
                matching.append(n)
    return matching


def _match_indexed_reference(
    param: str, nodes: List[str], source_resource: str
) -> List[str]:
    """Find the resources a parameter names by count index (resource[0])."""
    # First try the node name (without ~suffix) as a substring of param.
    # This is naturally precise and handles non-module cases.
    matching = list(
        dict.fromkeys(s for s in nodes if helpers.has_name(param, s.split("~")[0]))
    )
    if matching:
        return matching

    # If no match found, try ref-in-node with module scoping.
    # This handles module-prefixed nodes where the param lacks the prefix
    # (e.g., param="${aws_route_table.public[0].id}" but node is
    # "module.vpc.aws_route_table.public[0]~1").
    source_base = source_resource.split("~")[0]
    source_parts = source_base.split(".")
    module_prefix = (
        ".".join(source_parts[:-2]) + "."
        if "module." in source_base and len(source_parts) > 2
        else ""
    )
    for r in helpers.extract_terraform_resource(param):
        idx_match = re.match(r"\[\d+\]", param[param.find(r) + len(r) :])
        ref = r + idx_match.group() if idx_match else r
        matching.extend(
            [
                s
                for s in nodes
                if helpers.has_name(s, ref)
                and s not in matching
                and s.startswith(module_prefix)
            ]
        )
    return matching


def _match_plain_reference(
    param: str, nodes: List[str], source_resource: str
) -> List[str]:
    """Find the resources a parameter names without a count index."""
    matching: List[str] = []
    source_scope = helpers.module_address(source_resource)
    for r in helpers.extract_terraform_resource(param):
        candidates = {
            s
            for s in nodes
            if (
                helpers.has_name(s, r)
                or helpers.has_name(s, helpers.cleanup_curlies(r))
            )
            and s not in matching
        }
        # A plain reference like aws_s3_bucket.this, written inside a module,
        # means the resource in that same module instance. Without scoping
        # it also matched the resource in every other call of the module
        # (issue #294). Fall back to all candidates when the instance has
        # none, so references passed in through a variable still resolve.
        if source_resource and not r.startswith("module."):
            scoped = {
                s for s in candidates if helpers.module_address(s) == source_scope
            }
            candidates = scoped or candidates
        matching.extend(candidates)
    return matching


def _find_matching_resources(
    param: str, nodes: List[str], source_resource: str = ""
) -> List[str]:
    """Find resources that match the parameter value.

    Args:
        param: Parameter value to search for references
        nodes: List of all resource nodes
        source_resource: The resource whose params are being scanned (for module scoping)

    Returns:
        List of matching resource names
    """
    # Normalize count.index references by removing the index placeholder
    # This allows ${resource.name[count.index].id} to match resource.name
    normalized_param = param.replace("[count.index]", "")
    if re.search(r"\[\d+\]", normalized_param) and "[*]" not in normalized_param:
        return _match_indexed_reference(normalized_param, nodes, source_resource)
    return _match_plain_reference(normalized_param, nodes, source_resource)


def _should_reverse_arrow(
    param: str, resource_associated_with: str, REVERSE_ARROW_LIST: List[str]
) -> bool:
    """Determine if arrow direction should be reversed.

    Args:
        param: Parameter value being checked
        resource_associated_with: Resource name being checked
        REVERSE_ARROW_LIST: List of patterns that trigger arrow reversal

    Returns:
        True if arrow should be reversed
    """
    reverse_origin_match = [s for s in REVERSE_ARROW_LIST if s in str(param)]
    if len(reverse_origin_match) == 0:
        return False

    # Prevent double reversal if both sides match
    reverse_dest_match = [
        s for s in REVERSE_ARROW_LIST if s in resource_associated_with
    ]
    if len(reverse_dest_match) > 0:
        if REVERSE_ARROW_LIST.index(reverse_dest_match[0]) < REVERSE_ARROW_LIST.index(
            reverse_origin_match[0]
        ):
            return False

    return True


def _numbered_nodes_match(matched_resource: str, resource_associated_with: str) -> bool:
    """Check if numbered nodes have matching suffixes.

    Args:
        matched_resource: First resource name
        resource_associated_with: Second resource name

    Returns:
        True if both have ~ suffix and suffixes match, or if no suffix check needed
    """
    # Match numbered nodes with same suffix
    if "~" in matched_resource and "~" in resource_associated_with:
        matched_resource_no = matched_resource.split("~")[1]
        resource_associated_with_no = resource_associated_with.split("~")[1]
        if matched_resource_no != resource_associated_with_no:
            return False
    return True


def _instance_base(node: str) -> str:
    """Strip for_each keys, count indexes and ~N suffixes from a node name."""
    return re.sub(r"~\d+$", "", helpers.remove_brackets_and_numbers(node))


def _foreach_key(node: str) -> Optional[str]:
    """Return a node's innermost quoted for_each key, if it has one.

    Handles the legacy doubled form (``this["a"][a]``) written by older
    versions, since replay files in the wild still contain it.
    """
    keys = re.findall(r'\["([^"]*)"\]', node)
    return keys[-1] if keys else None


def _resolved_metadata(node: str, tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Both metadata views merged, with concrete plan values winning.

    There are two views of every resource and they disagree. The plan view has
    values Terraform could resolve; merge_metadata() then overwrites them with
    the original HCL expressions, which is how references are discovered in the
    first place. Neither is sufficient alone.

    Preferring the plan view outright was wrong. terravision forces a local
    backend so the plan runs against empty state and reports every resource as
    to-be-created - by design, so that a diagram shows the whole architecture.
    Provider-assigned values are therefore almost never known: across the test
    corpus only 21% of ids and 23% of arns are concrete, the rest arriving as
    the bare "(known after apply)" marker. When an attribute is unknown the
    HCL expression is the only evidence left, and it names the target instance
    exactly, key and all.

    Names survive far better (92% concrete) because they are usually written in
    the config rather than assigned, which is why rule 2 does the real work.
    """

    def view(name: str) -> Dict[str, Any]:
        """One view's entry, tolerating the ~N suffix on the node key.

        Numbering is applied to the graph after metadata is collected, so a
        counted instance is keyed as resource~1 in the graph but plainly as
        resource in the plan. Looking up only the exact key silently returned
        nothing and left the HCL expression standing where a resolved value
        existed - which is how a VNET ended up named "VNET.${each.key}".
        """
        store = tfdata.get(name, {})
        return store.get(node) or store.get(node.split("~")[0]) or {}

    hcl = view("meta_data")
    plan = view("original_metadata")
    if not plan:
        return hcl
    merged = dict(hcl)
    for attribute, value in plan.items():
        if _is_concrete(value) or attribute not in merged:
            merged[attribute] = value
    return merged


def _is_concrete(value: Any) -> bool:
    """True for a usable resolved string.

    Guards against unresolved interpolations and against the placeholders that
    stand in for a value Terraform never supplied. Both survive as strings and
    so used to pass this check:

      * "(known after apply)" arrives from the plan as the boolean True, but
        variable resolution rewrites it to the *string* "True" - which then
        outranked the HCL expression naming the instance exactly.
      * an unresolved variable is left as empty quotes ('"" ') or whitespace,
        which is what stopped a marketplace appliance being recognised by its
        publisher.
    """
    if not isinstance(value, str) or "${" in value:
        return False
    stripped = value.strip().strip("\"'").strip()
    return bool(stripped) and stripped != "True"


def _instances_named_in(candidates: List[str], texts: List[str]) -> List[str]:
    """The candidates whose own address appears in one of the texts."""
    return [
        candidate
        for candidate in candidates
        if any(candidate.split("~")[0] in text for text in texts)
    ]


def _has_identity_in(metadata: Dict[str, Any], values: Set[str]) -> bool:
    """Whether a resource's provider-assigned id is, or starts, one of ``values``."""
    for attribute in ("id", "arn", "self_link"):  # most specific first
        identity = metadata.get(attribute)
        if _is_concrete(identity) and (
            identity in values
            or any(value.startswith(identity + "/") for value in values)
        ):
            return True
    return False


def _has_name_in(metadata: Dict[str, Any], values: Set[str]) -> bool:
    """Whether a resource's name in the plan is one of ``values``."""
    name = metadata.get("name")
    return _is_concrete(name) and name in values


def _key_nests_under(child_key: Optional[str], parent_key: Optional[str]) -> bool:
    """Whether two for_each keys are equal or nested: "apps.web" under "apps"."""
    if not child_key or not parent_key:
        return False
    return child_key == parent_key or child_key.startswith(
        tuple(parent_key + separator for separator in ".-/")
    )


def _only(matches: List[str]) -> Optional[str]:
    """The single match, or None when there are none or several."""
    return matches[0] if len(matches) == 1 else None


def _identify_instance(
    candidates: List[str],
    source_node: str,
    source_key: Optional[str],
    tfdata: Dict[str, Any],
) -> Optional[str]:
    """Pick the single instance a resource refers to, or None if still unclear.

    Four rules, most reliable first. Each needs exactly one winner - two
    matches leaves the instance as ambiguous as none at all.
    """
    source_leaves = [
        path[-1] for path in dict_generator(_resolved_metadata(source_node, tfdata))
    ]
    # Every concrete string the source resolved to - the haystack for rules 2 and 3
    source_values = {leaf for leaf in source_leaves if _is_concrete(leaf)}
    # Every string it carries, including the HCL expressions _is_concrete
    # rejects - the haystack for rule 1
    source_text = [leaf for leaf in source_leaves if isinstance(leaf, str)]

    # 1. A reference naming the instance's own address. "${azurerm_x.y["k"].id}"
    #    identifies its target exactly, so it outranks every inference below.
    #    It ranks first because terravision plans against empty state, so on a
    #    greenfield plan - which is most of them - this is the only evidence
    #    that exists at all.
    by_reference = _only(_instances_named_in(candidates, source_text))
    if by_reference:
        return by_reference

    # 2. Provider-assigned id, matched two ways because providers differ:
    #    - exact: AWS children carry an explicit pointer to the parent, so a
    #      subnet's vpc_id IS the vpc's id ("vpc-0prod"). ARNs do not nest.
    #    - prefix: Azure and GCP have no such pointer, but their ARM ids and
    #      self_links nest, so a subnet id of ".../virtualNetworks/vnet-sec/
    #      subnets/mgmt01" starts with its parent VNET's id.
    metadata = {c: _resolved_metadata(c, tfdata) for c in candidates}
    by_id = _only(
        [c for c in candidates if _has_identity_in(metadata[c], source_values)]
    )
    if by_id:
        return by_id

    # 3. Resource name, as recorded in the plan. This is the rule that does
    #    most of the real work: names are usually written in the config rather
    #    than assigned by the provider, so 92% of them are concrete against
    #    21% of ids.
    by_name = _only([c for c in candidates if _has_name_in(metadata[c], source_values)])
    if by_name:
        return by_name

    # 4. Instance key. Last resort for greenfield plans where ids and names are
    #    still unknown; relies on the convention of nesting child keys under
    #    parent keys ("apps.web" under "apps"), so it ranks below real values.
    return _only(
        [c for c in candidates if _key_nests_under(source_key, _foreach_key(c))]
    )


def _iterates_every_instance(expression: str, base: str) -> bool:
    """True when a for expression loops over every instance of a resource.

    ``[for s in aws_subnet.this : s.id]`` is how for_each resources are listed,
    since they have no splat. It references the whole resource, exactly as
    ``aws_subnet.this[*].id`` does, and is one-to-many for the same reason.
    An indexed loop source such as ``aws_subnet.this[each.key]`` is not.
    """
    name = re.escape(helpers.get_no_module_name(base))
    pattern = rf"\bfor\b[^\]]*?\bin\s+(?:module\.\w+\.)*{name}\s*[:\]]"
    return re.search(pattern, expression) is not None


def _record_ambiguous_instance(
    source_node: str, candidates: List[str], tfdata: Dict[str, Any]
) -> None:
    """Warn about a connection we dropped because the instance was ambiguous.

    Dropping beats guessing, but it must never be silent - a missing arrow is
    otherwise indistinguishable from a resource that genuinely has no links.
    The full list is kept in tfdata so `--debug` dumps record it too.
    """
    record = (
        f"{source_node} -> {_instance_base(candidates[0])} "
        f"({len(candidates)} instances, none identifiable)"
    )
    dropped = tfdata.setdefault("ambiguous_instance_refs", [])
    if record in dropped:
        return
    dropped.append(record)
    click.echo(
        click.style(
            f"   WARNING: ambiguous for_each reference, connection omitted: {record}",
            fg="yellow",
        )
    )


def _disambiguate_instances(
    matching: List[str], source_node: str, path: List[Any], tfdata: Dict[str, Any]
) -> List[str]:
    """Narrow a fan-out of for_each instances down to the one that is referenced.

    A reference like ${aws_vpc.this[each.key].id} matches every instance of
    aws_vpc.this, because the key is only known to Terraform. Left alone, every
    parent claims every child and the renderer can no longer nest anything.

    Walks each set of same-resource candidates and decides between four cases.
    """
    if len(matching) < 2:
        return matching

    # Candidates of different resources are judged separately, so bucket them
    # by base address: aws_vpc.this["a"] and aws_vpc.this["b"] land together.
    groups: Dict[str, List[str]] = {}
    for candidate in matching:
        groups.setdefault(_instance_base(candidate), []).append(candidate)

    source_key = _foreach_key(source_node)
    narrowed: List[str] = []

    for candidates in groups.values():
        # Case 1: one candidate, or count instances like aws_subnet.this[0]~1,
        # which _numbered_nodes_match() already pairs by position. Not ours.
        if len(candidates) == 1 or not any(_foreach_key(c) for c in candidates):
            narrowed.extend(candidates)
            continue

        # Case 2: one instance is positively identifiable, so use it. This is
        # tried before the one-to-many check below because a resource that
        # depends_on a whole for_each resource usually still *belongs* to one
        # instance of it - a VNET peering waits on every subnet, but it sits in
        # exactly one VNET.
        winner = _identify_instance(candidates, source_node, source_key, tfdata)
        if winner:
            narrowed.append(winner)
            continue

        # Case 3: nothing singles one out, but a splat (aws_subnet.this[*].id)
        # or a for expression over the whole resource
        # ([for s in aws_subnet.this : s.id]) is one-to-many by definition, so
        # keep every instance.
        # NB depends_on is NOT treated this way even though Terraform waits on
        # every instance: it expresses creation ORDER, not architecture. A VNET
        # peering that depends_on a VPN gateway is saying "build that first",
        # not "I am attached to it" - honouring it re-introduced fan-outs of
        # 20+ nodes on real infrastructure. A bare `aws_subnet.this` is not
        # one-to-many either, since `terraform show -json` normalises
        # `this[each.key].id` down to the base address.
        expression = str(path[-1]) if path else ""
        if "[*]" in expression or _iterates_every_instance(
            expression, _instance_base(candidates[0])
        ):
            narrowed.extend(candidates)
            continue

        # Case 4: undecidable. Connect to nothing rather than to everything -
        # one wrong parent stops the whole diagram nesting, one missing edge
        # costs a single line.
        _record_ambiguous_instance(source_node, candidates, tfdata)

    return narrowed


def _add_connection_pair(
    connection_pairs: List[str],
    matched_resource: str,
    resource_associated_with: str,
    reverse: bool,
    tfdata: Dict[str, Any],
) -> None:
    """Add connection pair in appropriate direction.

    Args:
        connection_pairs: List to append connection pairs to
        matched_resource: Matched resource name
        resource_associated_with: Origin resource name
        reverse: Whether to reverse arrow direction
        tfdata: Terraform data dictionary
    """
    if reverse:
        # Reversed: matched -> resource
        if (
            resource_associated_with not in tfdata["graphdict"][matched_resource]
            and matched_resource not in tfdata["graphdict"][resource_associated_with]
        ):
            connection_pairs.append(matched_resource)
            connection_pairs.append(resource_associated_with)
    else:
        # Normal: resource -> matched
        if (
            matched_resource not in tfdata["graphdict"][resource_associated_with]
            and matched_resource not in connection_pairs
        ):
            connection_pairs.append(resource_associated_with)
            connection_pairs.append(matched_resource)


def check_relationship(
    resource_associated_with: str, plist: List[Any], tfdata: Dict[str, Any]
) -> List[str]:
    """Check if a resource references other known resources.

    Scans resource parameters for references to other Terraform resources,
    detecting both explicit references and implied connections based on keywords.

    Args:
        resource_associated_with: Resource name being checked
        plist: List of parameter values from the resource
        tfdata: Terraform data dictionary with node_list and hidden nodes

    Returns:
        List of connection pairs [origin, dest, origin, dest, ...]
    """
    # Load provider-specific constants
    constants = _load_config_constants(tfdata)
    IMPLIED_CONNECTIONS = constants["IMPLIED_CONNECTIONS"]
    REVERSE_ARROW_LIST = constants["REVERSE_ARROW_LIST"]

    nodes = tfdata["node_list"]
    hidden = tfdata["hidden"]
    connection_pairs: List[str] = list()

    # Scan each parameter for resource references
    for p in plist:
        param = str(p)
        matching = _find_matching_resources(param, nodes, resource_associated_with)
        # A for_each reference matches every instance of the target resource;
        # keep only the instance this resource actually points at
        matching = _disambiguate_instances(
            matching, resource_associated_with, plist, tfdata
        )
        implied = _find_implied_connections(param, nodes, IMPLIED_CONNECTIONS)
        # Combine explicit and implied matches, avoiding duplicates
        matching.extend([m for m in implied if m not in matching])

        # Process matched resources
        for matched_resource in matching:
            # Skip hidden resources
            if (
                matched_resource not in hidden
                and resource_associated_with not in hidden
                and _numbered_nodes_match(matched_resource, resource_associated_with)
            ):
                # Check if arrow direction should be reversed
                reverse = _should_reverse_arrow(
                    param, resource_associated_with, REVERSE_ARROW_LIST
                )

                # Add connection pair in appropriate direction
                _add_connection_pair(
                    connection_pairs,
                    matched_resource,
                    resource_associated_with,
                    reverse,
                    tfdata,
                )

    return connection_pairs


def _module_calls(
    all_module: Dict[str, Any],
) -> Generator[Tuple[str, Dict[str, Any]], None, None]:
    """Each module call's name and arguments, file by file."""
    for module_list in all_module.values():
        if not isinstance(module_list, list):
            continue
        for module_dict in (m for m in module_list if isinstance(m, dict)):
            for module_name, module_metadata in module_dict.items():
                if isinstance(module_metadata, dict):
                    yield module_name, module_metadata


def _link_resources(
    graphdict: Dict[str, List[str]], origins: List[str], targets: List[str]
) -> None:
    """Link each origin to each target, leaving out groups."""
    for origin in origins:
        if helpers.is_group(origin) or origin not in graphdict:
            continue
        for target in targets:
            if not helpers.is_group(target):
                add_connection(graphdict, origin, target)


def _link_direct_references(
    module_name: str,
    module_text: str,
    origins: List[str],
    tfdata: Dict[str, Any],
    graphdict: Dict[str, List[str]],
) -> None:
    """Link a module to resources it names (module.s3_bucket.aws_s3_bucket.this)."""
    # Any provider resource (e.g., aws_|google_|azurerm_)
    provider_pattern = "|".join(
        p.replace("_", r"\_") for p in _get_provider_config(tfdata).PROVIDER_PREFIX
    )
    references = re.findall(
        rf"module\.(\w+)\.({provider_pattern}\w+)\.(\w+)", module_text
    )
    for ref_module_name, resource_type, resource_name in set(references):
        if ref_module_name == module_name:
            continue
        address = f"module.{ref_module_name}.{resource_type}.{resource_name}"
        targets = [n for n in tfdata["node_list"] if address in n]
        _link_resources(graphdict, origins, targets)


def _link_output_references(
    module_name: str,
    module_text: str,
    origins: List[str],
    tfdata: Dict[str, Any],
    graphdict: Dict[str, List[str]],
) -> None:
    """Link a module to what other modules' outputs hold (module.s3.bucket_id)."""
    provider_prefixes = tuple(_get_provider_config(tfdata).PROVIDER_PREFIX)
    references = re.findall(r"module\.(\w+)\.(\w+)", module_text)
    for ref_module_name, output_name in set(references):
        # A name with a provider prefix is a direct reference, linked already
        if ref_module_name == module_name or output_name.startswith(provider_prefixes):
            continue
        targets = resolve_module_output_to_resources(
            ref_module_name, output_name, tfdata
        )
        _link_resources(graphdict, origins, targets)


def scan_module_relationships(
    tfdata: Dict[str, Any], graphdict: Dict[str, List[str]]
) -> None:
    """Scan module-to-module relationships via output references and direct resource references."""
    if not tfdata.get("all_module"):
        return

    for module_name, module_metadata in _module_calls(tfdata["all_module"]):
        module_resources = [
            n for n in tfdata["node_list"] if n.startswith(f"module.{module_name}.")
        ]
        if not module_resources:
            continue
        module_text = str(module_metadata)
        _link_direct_references(
            module_name, module_text, module_resources, tfdata, graphdict
        )
        _link_output_references(
            module_name, module_text, module_resources, tfdata, graphdict
        )


def add_connection(graphdict: Dict, origin: str, dest: str) -> None:
    """Add connection between origin and dest nodes."""
    if dest in graphdict[origin] or _is_type(origin, "FIREWALL_GROUP_TYPES"):
        return
    click.echo(f"   {origin} --> {dest}")
    graphdict[origin].append(dest)
    # Replace unnumbered with numbered version
    if "~" in origin and "~" in dest and dest.split("~")[0] in graphdict[origin]:
        graphdict[origin].remove(dest.split("~")[0])


def resolve_module_output_to_resources(
    module_name: str, output_name: str, tfdata: Dict[str, Any]
) -> List[str]:
    """Resolve module output reference to actual resource names.

    Args:
        module_name: Name of the module being referenced
        output_name: Name of the output variable
        tfdata: Terraform data dictionary

    Returns:
        List of actual resource names that the output references
    """
    resources = []
    # Search through output files for matching module
    for file in tfdata.get("all_output", {}).keys():
        if helpers.output_file_matches_module(file, module_name, tfdata):
            for output_dict in tfdata["all_output"][file]:
                if output_name in output_dict:
                    output_value = output_dict[output_name].get("value", "")
                    # Extract resource references from output value
                    resource_refs = helpers.extract_terraform_resource(
                        str(output_value)
                    )
                    for ref in resource_refs:
                        # Find matching nodes in node_list
                        matching = [n for n in tfdata["node_list"] if ref in n]
                        resources.extend(matching)
                    break
    return resources


def _get_base_node_name(node: str, tfdata: Dict[str, Any]) -> str:
    """Determine base node name by stripping suffixes."""
    if node not in tfdata["meta_data"].keys():
        nodename = helpers.without_own_index(node)
    else:
        nodename = node
    return nodename


def _should_skip_node(node: str, nodename: str) -> bool:
    """Check if node should be skipped during relationship scanning."""
    return (
        helpers.get_no_module_name(nodename).startswith("random")
        or _is_type(node, "FIREWALL_GROUP_TYPES")
        or helpers.get_no_module_name(node).startswith("null")
    )


def _get_metadata_generator(node: str, nodename: str, tfdata: Dict[str, Any]):
    """Get metadata generator for parameter scanning.

    Note: Mutates tfdata["meta_data"] by copying from original_metadata if needed.
    """
    if nodename not in tfdata["meta_data"].keys():
        if node in tfdata["original_metadata"]:
            # Mutation: populate meta_data from original_metadata
            tfdata["meta_data"][node] = copy.deepcopy(tfdata["original_metadata"][node])
            return dict_generator(tfdata["original_metadata"][node])
        # No metadata available for this node; return empty generator
        return iter([])
    return dict_generator(tfdata["meta_data"][nodename])


def _process_connection_pairs(
    matching_result: List[str], tfdata: Dict[str, Any]
) -> Dict[str, Any]:
    """Process connection pairs and add to graphdict.

    Returns mutated tfdata.
    """
    for i in range(0, len(matching_result), 2):
        origin = matching_result[i]
        dest = matching_result[i + 1]
        c_list = list(tfdata["graphdict"][origin])
        # Add connection if not exists and not security group
        if dest not in c_list and not _is_type(origin, "FIREWALL_GROUP_TYPES"):
            click.echo(f"   {origin} --> {dest}")
            c_list.append(dest)
            # Replace unnumbered with numbered version
            if "~" in origin and "~" in dest and dest.split("~")[0] in c_list:
                c_list.remove(dest.split("~")[0])
        # Update graphdict with new connections
        tfdata["graphdict"][origin] = c_list

    return tfdata


def _scan_node_relationships(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Scan each node for relationships with other resources.

    Returns mutated tfdata.
    """
    for node in tfdata["node_list"]:
        nodename = _get_base_node_name(node, tfdata)

        # Skip certain resource types
        if _should_skip_node(node, nodename):
            continue

        # Get metadata generator for parameter scanning
        dg = _get_metadata_generator(node, nodename, tfdata)

        # Check each parameter for relationships
        for param_item_list in dg:
            matching_result = check_relationship(node, param_item_list, tfdata)
            # Process connection pairs
            if matching_result and len(matching_result) >= 2:
                tfdata = _process_connection_pairs(matching_result, tfdata)

    return tfdata


def _add_data_source_nodes(
    tfdata: Dict[str, Any],
    referenced: Set[str],
    data_source_meta: Dict[str, Dict[str, Any]],
) -> int:
    """Add the referenced data sources to the graph; returns how many were new."""
    new_nodes = [n for n in referenced if n not in tfdata["graphdict"]]
    for node_name in new_nodes:
        tfdata["graphdict"][node_name] = list()
        tfdata["node_list"].append(node_name)
        meta = data_source_meta[node_name]
        meta["module"] = "main"
        meta["_data_source"] = True
        tfdata["meta_data"][node_name] = meta

    if new_nodes:
        click.echo(
            click.style(
                f"\nInjected {len(new_nodes)} data source(s) as diagram nodes",
                fg="white",
                bold=True,
            )
        )
        for node_name in sorted(referenced):
            click.echo(f"   {node_name}")
    return len(new_nodes)


def inject_data_source_nodes(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Inject data source references as synthetic graph nodes.

    Scans managed resources for references to data sources (e.g.,
    ``data.aws_lb.main``).  When full metadata is available in the plan's
    ``prior_state``, a node is created in ``graphdict`` / ``meta_data`` so
    that ``add_relations`` can wire it up automatically.

    Args:
        tfdata: Terraform data dictionary (must already contain graphdict,
                meta_data, all_resource, and plandata)

    Returns:
        Updated tfdata with injected data-source nodes
    """
    plandata = tfdata.get("plandata", {})
    prior_state = plandata.get("prior_state", {})
    if not prior_state:
        return tfdata

    # Data source types that are purely for lookups and never represent
    # infrastructure on a diagram (AZ names, the current region, AMI ids...)
    EXCLUDED_DATA_SOURCE_TYPES = _types_on_any_cloud("LOOKUP_DATA_SOURCE_TYPES")

    # Build index of all data sources from prior_state with their full metadata
    data_source_meta: Dict[str, Dict[str, Any]] = {}
    _collect_data_sources(
        prior_state.get("values", {}).get("root_module", {}),
        data_source_meta,
        EXCLUDED_DATA_SOURCE_TYPES,
    )

    # Scan all_resource for data.<type>.<name> references
    referenced = _find_referenced_data_sources(tfdata, data_source_meta)
    if not referenced:
        return tfdata

    injected = _add_data_source_nodes(tfdata, referenced, data_source_meta)

    # Create edges from managed resources to injected data source nodes.
    # handle_metadata_vars may resolve data source refs (e.g.
    # "${data.aws_subnet.x.id}") to "UNKNOWN", destroying the reference
    # before add_relations can use it.  Scanning all_resource directly
    # ensures edges are created while the original HCL references are
    # still available.
    _create_data_source_edges(tfdata, referenced)

    # Synthesize VPC node when injected subnets/ALBs have vpc_id but no
    # aws_vpc exists in the graph.  This gives the diagram a container for
    # resources that reference infrastructure via data sources.
    _synthesize_vpc_from_data_sources(tfdata)

    # Re-run VPC→subnet linking since add_vpc_implied_relations in
    # setup_tfdata ran before data source nodes existed.
    has_vpc = any(_is_type(k, "NETWORK_TYPES") for k in tfdata["graphdict"])
    has_subnet = any(_is_type(k, "SUBNET_TYPES") for k in tfdata["graphdict"])
    if has_vpc and has_subnet:
        from modules.tfwrapper import add_vpc_implied_relations

        tfdata = add_vpc_implied_relations(tfdata)

    # Place injected data source nodes into subnets by matching
    # subnet_id/subnets metadata against subnet node IDs.
    if injected:
        _place_data_sources_in_subnets(tfdata, referenced)

    return tfdata


def _link_once(graph: Dict[str, List[str]], source: str, target: str) -> None:
    """Link ``source`` to ``target`` unless it is linked already."""
    if target not in graph.get(source, []):
        graph.setdefault(source, []).append(target)


def _injected_node(graph_name: str, data_source_nodes: Set[str]) -> Optional[str]:
    """The injected node a terraform graph name stands for, or None.

    tfgraph uses "data.<type>.<name>", graphdict uses "<type>.<name>".
    """
    node = graph_name.removeprefix("data.")
    return node if node != graph_name and node in data_source_nodes else None


def _add_data_source_edge(
    tfdata: Dict[str, Any], head: str, tail: str, data_source_nodes: Set[str]
) -> None:
    """Add one terraform graph edge that has an injected data source at an end.

    Edge semantics: tail depends on head, so in graphdict
    head (dependency) → [tail (dependent)].
    """
    graph = tfdata["graphdict"]
    head_ds = _injected_node(head, data_source_nodes)
    tail_ds = _injected_node(tail, data_source_nodes)

    # VPC-type data sources should NOT create direct edges to resources.
    # VPC→resource relationships are mediated through subnets/AZs in the
    # diagram.  A ``vpc_id = data.aws_vpc.x.id`` reference is just an ID
    # lookup, not a parent-child relationship.
    unlinked_types = _types_on_any_cloud("UNLINKED_DATA_SOURCE_TYPES")
    if any(ds and ds.split(".")[0] in unlinked_types for ds in (head_ds, tail_ds)):
        return

    if head_ds:
        # Data source is the dependency; find managed resource (tail)
        for node in [k for k in graph if helpers.is_or_copies(k, tail)]:
            _link_once(graph, head_ds, node)
    if tail_ds:
        # Data source depends on a managed resource (head)
        for node in [k for k in graph if helpers.is_or_copies(k, head)]:
            _link_once(graph, node, tail_ds)


def _create_data_source_edges(
    tfdata: Dict[str, Any], data_source_nodes: Set[str]
) -> None:
    """Create graph edges between injected data source nodes and managed resources.

    Re-processes terraform graph edges that were skipped during tf_makegraph
    because data source nodes didn't exist in graphdict at that time.
    Only creates edges that terraform itself determined are real dependencies,
    avoiding false edges from simple ID lookups (e.g. vpc_id = data.aws_vpc.x.id).

    Args:
        tfdata: Terraform data dictionary (must contain tfgraph)
        data_source_nodes: Set of injected data source node names (without
            ``data.`` prefix, e.g. ``aws_subnet.private_subnet``)
    """
    tfgraph = tfdata.get("tfgraph", {})
    objects = tfgraph.get("objects", [])
    edges = tfgraph.get("edges", [])
    if not objects or not edges:
        return

    # Build gvid → name lookup from graph objects
    gvid_names: Dict[int, str] = {
        item["_gvid"]: str(item.get("name", item.get("label", ""))) for item in objects
    }
    for edge in edges:
        _add_data_source_edge(
            tfdata,
            gvid_names.get(edge["head"], ""),
            gvid_names.get(edge["tail"], ""),
            data_source_nodes,
        )


def _data_source_subnets_by_vpc(tfdata: Dict[str, Any]) -> Dict[str, List[str]]:
    """The injected subnets of each vpc_id their metadata names."""
    vpc_subnets: Dict[str, List[str]] = {}
    for node_name, meta in tfdata.get("meta_data", {}).items():
        if not meta.get("_data_source"):
            continue
        vpc_id = meta.get("vpc_id", "")
        if not vpc_id or not isinstance(vpc_id, str):
            continue
        if node_name.startswith(_types_on_any_cloud("SUBNET_TYPES")):
            vpc_subnets.setdefault(vpc_id, []).append(node_name)
    return vpc_subnets


def _vpc_cidr_around(subnet_cidrs: List[str]) -> Optional[str]:
    """A VPC address range for its subnets' ranges, or None if they give none."""
    try:
        networks = [ipaddress.ip_network(c, strict=False) for c in subnet_cidrs]
        if not networks:
            return None
        # Use the first subnet's address with a /16 as a reasonable VPC CIDR
        first = networks[0]
        return str(
            ipaddress.ip_network(
                f"{first.network_address}/{min(first.prefixlen - 8, 16)}",
                strict=False,
            )
        )
    except (ValueError, TypeError):
        return None


def _synthesize_vpc_from_data_sources(tfdata: Dict[str, Any]) -> None:
    """Create a synthetic VPC node when data sources provide vpc_id but no VPC exists.

    Scans injected data source nodes (subnets, ALBs, etc.) for vpc_id metadata.
    If no aws_vpc node exists in the graph, creates one so the diagram has a
    container for VPC-scoped resources. Links injected subnets to the VPC.

    Args:
        tfdata: Terraform data dictionary (modified in place)
    """
    if any(_is_type(k, "NETWORK_TYPES") for k in tfdata["graphdict"]):
        return

    for vpc_id, subnets in _data_source_subnets_by_vpc(tfdata).items():
        # Create synthetic VPC node named after the vpc_id
        vpc_node = f"{_types_on_any_cloud('NETWORK_TYPES')[0]}{vpc_id}"
        vpc_meta: Dict[str, Any] = {
            "module": "main",
            "_data_source": True,
            "_synthetic": True,
            "id": vpc_id,
        }

        # Try to derive a VPC CIDR that encompasses all subnets
        subnet_cidrs = [tfdata["meta_data"][s].get("cidr_block", "") for s in subnets]
        vpc_cidr = _vpc_cidr_around([cidr for cidr in subnet_cidrs if cidr])
        if vpc_cidr:
            vpc_meta["cidr_block"] = vpc_cidr

        tfdata["graphdict"][vpc_node] = list()
        tfdata["node_list"].append(vpc_node)
        tfdata["meta_data"][vpc_node] = vpc_meta

        click.echo(
            click.style(
                f"\nSynthesized VPC node: {vpc_node}",
                fg="white",
                bold=True,
            )
        )


def _subnets_by_id(tfdata: Dict[str, Any]) -> Dict[str, str]:
    """The subnet node that has each subnet ID."""
    subnet_id_map: Dict[str, str] = {}
    for node_name in tfdata["graphdict"]:
        if not _is_type(node_name, "SUBNET_TYPES"):
            continue
        sid = tfdata.get("meta_data", {}).get(node_name, {}).get("id", "")
        if sid:
            subnet_id_map[sid] = node_name
    return subnet_id_map


def _subnet_ids_in(metadata: Dict[str, Any]) -> List[str]:
    """The subnet IDs in a resource's ``subnet_id`` and ``subnets`` attributes."""
    subnet_id = metadata.get("subnet_id", "")
    subnets_list = metadata.get("subnets", [])
    found = [subnet_id] if subnet_id and isinstance(subnet_id, str) else []
    if isinstance(subnets_list, list):
        found.extend(s for s in subnets_list if isinstance(s, str))
    return found


def _place_data_sources_in_subnets(
    tfdata: Dict[str, Any], data_source_nodes: Set[str]
) -> None:
    """Place injected data source nodes into subnets by matching IDs.

    Checks each injected node's ``subnet_id`` (singular) or ``subnets``
    (plural list) metadata against the ``id`` of subnet nodes already in
    the graph.  Creates a subnet → node edge when a match is found.

    This handles resources like data source ALBs where terraform graph
    doesn't provide subnet dependency edges.

    Args:
        tfdata: Terraform data dictionary (modified in place)
        data_source_nodes: Set of injected data source node names
    """
    subnet_id_map = _subnets_by_id(tfdata)
    for node_name in data_source_nodes:
        # Skip subnet nodes themselves
        if _is_type(node_name, "SUBNET_TYPES"):
            continue
        meta = tfdata.get("meta_data", {}).get(node_name, {})
        known = [sid for sid in _subnet_ids_in(meta) if sid in subnet_id_map]
        if known:
            _link_once(tfdata["graphdict"], subnet_id_map[known[0]], node_name)


def _collect_data_sources(
    module_block: Dict[str, Any],
    result: Dict[str, Dict[str, Any]],
    excluded_types: Set[str],
) -> None:
    """Recursively collect data sources from prior_state module tree.

    Args:
        module_block: A root_module or child_module block from prior_state
        result: Dict to populate, mapping node name to metadata values
        excluded_types: Data source types to skip (lookup-only resources)
    """
    for resource in module_block.get("resources", []):
        if resource.get("mode") != "data":
            continue
        res_type = resource.get("type", "")
        if res_type in excluded_types:
            continue
        # Build node name as <type>.<name> (same format as managed resources)
        address = resource.get("address", "")
        # address is like "data.aws_lb.main" or "module.x.data.aws_lb.main"
        # Strip the "data." prefix to get the node name used in graphdict
        if ".data." in address:
            # Module-scoped: module.x.data.aws_lb.main -> module.x.aws_lb.main
            node_name = address.replace(".data.", ".", 1)
        elif address.startswith("data."):
            node_name = address[len("data.") :]
        else:
            continue
        values = resource.get("values", {})
        if values:
            result[node_name] = copy.deepcopy(values)

    # Recurse into child modules
    for child in module_block.get("child_modules", []):
        _collect_data_sources(child, result, excluded_types)


def _find_referenced_data_sources(
    tfdata: Dict[str, Any],
    data_source_meta: Dict[str, Dict[str, Any]],
) -> Set[str]:
    """Scan all_resource for references to eligible data sources.

    Args:
        tfdata: Terraform data dictionary with all_resource
        data_source_meta: Available data sources keyed by node name

    Returns:
        Set of data source node names that are referenced by managed resources
    """
    all_resource = tfdata.get("all_resource", {})
    all_resource_str = str(all_resource)
    referenced: Set[str] = set()
    for node_name in data_source_meta:
        # Check for "data.<type>.<name>" pattern in resource attributes
        # node_name is like "aws_lb.main", so look for "data.aws_lb.main"
        data_ref = f"data.{node_name}"
        if data_ref in all_resource_str:
            referenced.add(node_name)
    return referenced


def add_relations(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Build final graph structure by detecting ALL resource relationships.

    Scans resource metadata to find cross references between resources/modules and adds
    connections to the graph. Handles hidden nodes and security groups specially.

    Args:
        tfdata: Terraform data dictionary with node_list and meta_data

    Returns:
        Updated tfdata with complete graphdict including all relationships
    """
    # Deep copy graphdict to prevent mutation issues during iteration
    tfdata["graphdict"] = copy.deepcopy(tfdata["graphdict"])

    created_resources = len(tfdata["node_list"])
    click.echo(
        click.style(
            f"\nChecking for additional links between {created_resources} resources..",
            fg="white",
            bold=True,
        )
    )

    # Scan each node for relationships
    tfdata = _scan_node_relationships(tfdata)

    # Scan module-to-module relationships
    scan_module_relationships(tfdata, tfdata["graphdict"])

    # Store immutable snapshot for reference
    tfdata["original_graphdict_with_relations"] = copy.deepcopy(tfdata["graphdict"])

    return tfdata


def _metadata_to_merge(
    resource: str, tfdata: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """A resource's metadata, kept under its name with or without its index."""
    meta_data = tfdata["meta_data"]
    res = resource if resource in meta_data else resource.split("~")[0]
    return meta_data.get(helpers.without_own_index(res)) or meta_data.get(resource)


def _record_consolidated_name(
    tfdata: Dict[str, Any], resource: str, consolidated_name: str
) -> None:
    """Remember which node a resource was merged into."""
    # Track name mapping for HTML renderer (new_name → original_name)
    name_map = tfdata.setdefault("resource_name_map", {})
    if resource == consolidated_name:
        return
    name_map[consolidated_name] = resource
    # Every name merged into the node, so annotations written
    # against the Terraform address still find it
    merged_into = tfdata.setdefault("consolidated_into", {})
    merged_into[resource] = consolidated_name
    merged_into.setdefault(resource.split("~")[0], consolidated_name)


def _merge_into_consolidated(
    tfdata: Dict[str, Any],
    resource: str,
    consolidated_name: str,
    resdata: Dict[str, Any],
) -> None:
    """Move a resource's metadata and links to the node it is drawn as."""
    graph, meta_data = tfdata["graphdict"], tfdata["meta_data"]
    if not meta_data.get(consolidated_name):
        graph[consolidated_name] = list()
        meta_data[consolidated_name] = dict()
    _record_consolidated_name(tfdata, resource, consolidated_name)
    # Use deepcopy to avoid shared references between consolidated nodes
    merged_data = copy.deepcopy(meta_data[consolidated_name])
    merged_data.update(copy.deepcopy(resdata))
    meta_data[consolidated_name] = merged_data
    # Merge connections using set union (deduplicates automatically)
    # BUT skip connections to resources that ALSO consolidate to the same target
    # (these are internal links within the consolidated group, not external connections)
    new_connections = set(graph.setdefault(consolidated_name, []))
    new_connections.update(
        conn
        for conn in graph[resource]
        if helpers.consolidated_node_check(conn, tfdata) != consolidated_name
    )
    graph[consolidated_name] = list(new_connections)
    # Only delete the original resource if it differs from the consolidated name;
    # otherwise we'd remove the node we just built.
    if resource != consolidated_name:
        helpers.delete_node(tfdata, resource, remove_from_connections=False)


def _link_to_consolidated_names(tfdata: Dict[str, Any], node: str) -> None:
    """Point a node's links at the nodes their targets are merged into.

    A link that would repeat another, or point back at the node, is dropped.
    """
    connections = tfdata["graphdict"][node]
    for index, connection in enumerate(connections):
        target = helpers.consolidated_node_check(connection, tfdata)
        if not target or target == connection:
            continue
        if target not in connections and node not in target:
            connections[index] = target
        else:
            # "null" keeps the positions right while the list is being read
            connections.insert(index, "null")
            connections.remove(connection)
    if "null" in connections:
        tfdata["graphdict"][node] = [c for c in connections if c != "null"]


def consolidate_nodes(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Consolidate similar resources into single nodes.

    Merges resources that should be represented as a single node in the diagram
    based on CONSOLIDATED_NODES configuration.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with consolidated nodes
    """
    for resource in dict(tfdata["graphdict"]):
        if "null_resource" in resource:
            helpers.delete_node(tfdata, resource, remove_from_connections=False)
            continue
        resdata = _metadata_to_merge(resource, tfdata)
        if not resdata:
            continue
        consolidated_name = helpers.consolidated_node_check(resource, tfdata)
        if consolidated_name:
            _merge_into_consolidated(tfdata, resource, consolidated_name, resdata)
        _link_to_consolidated_names(tfdata, consolidated_name or resource)

    return tfdata


def _without_copy_number(node: str) -> str:
    """Strip a trailing ~N suffix of any width (~2, ~10, ...)."""
    if "~" in node and node.rsplit("~", 1)[1].isdigit():
        return node.split("~")[0]
    return node


def _node_variant(node: str, tfdata: Dict[str, Any]) -> Union[str, bool]:
    """The variant type a node's own metadata asks for, or False."""
    node_name = _without_copy_number(node)
    prefixes = tuple(_get_provider_config(tfdata).PROVIDER_PREFIX)
    if not helpers.get_no_module_name(node_name).startswith(prefixes):
        return False
    # Numbered instances keep their metadata under the full node key
    # (fw01[0]~1), so fall back to it when the stripped name has none -
    # otherwise check_variant() sees None and no variant ever matches
    # Both views go in: check_variant() only substring-searches the
    # stringified dict, and either view may be the one holding the
    # evidence. A marketplace publisher ("paloaltonetworks") is
    # resolved in the plan but left as empty quotes in the HCL view
    # when its variable cannot be resolved, so reading HCL alone made
    # a firewall appliance read as a plain VM.
    metadata = {
        view: store.get(node_name) or store.get(node)
        for view, store in (
            ("plan", tfdata.get("original_metadata", {})),
            ("hcl", tfdata.get("meta_data", {})),
        )
    }
    return helpers.check_variant(node, metadata, tfdata)


def _connection_variant(resource: str, tfdata: Dict[str, Any]) -> Union[str, bool]:
    """The variant type the target of a link is drawn as, or False."""
    resource_name = _without_copy_number(resource)
    prefixes = tuple(_get_provider_config(tfdata).PROVIDER_PREFIX)
    if (
        not helpers.get_no_module_name(resource_name).startswith(prefixes)
        or "." not in resource
    ):
        return False
    return helpers.check_variant(
        resource, tfdata["meta_data"].get(resource_name), tfdata
    )


def _keeps_shared_name(
    resource: str, node: str, renamed_node: str, tfdata: Dict[str, Any]
) -> bool:
    """Whether a link from ``node`` keeps its target's name for shared services."""
    provider = get_primary_provider_or_default(tfdata)
    if renamed_node.startswith(f"{provider}_group.shared"):
        return True
    shared = tfdata["graphdict"].get(f"{provider}_group.shared_services", [])
    return resource in shared and "~" not in node


def _rename_link(
    tfdata: Dict[str, Any], node: str, resource: str, variant: str
) -> None:
    """Point a node's link at its target's variant name, moved to the end."""
    variant_name = variant + "." + resource.split(".")[1]
    new_list = list(tfdata["graphdict"][node])
    new_list.remove(resource)
    new_list.append(variant_name)
    tfdata["graphdict"][node] = new_list
    if resource in tfdata["meta_data"]:
        tfdata["meta_data"][variant_name] = copy.deepcopy(tfdata["meta_data"][resource])


def handle_variants(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Rename nodes based on resource variants.

    Applies variant suffixes to node names based on resource attributes
    (e.g., Lambda runtime, EC2 instance type) for better diagram clarity.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with variant node names
    """
    SPECIAL_RESOURCES = _load_config_constants(tfdata)["SPECIAL_RESOURCES"]

    # Loop through all top level nodes and rename if variants exist
    for node in dict(tfdata["graphdict"]):
        node_title = helpers.get_no_module_name(node).split(".")[1]
        renamed_node = node
        variant = _node_variant(node, tfdata)
        if variant and _node_type(node) not in SPECIAL_RESOURCES:
            renamed_node = variant + "." + node_title
            helpers.rename_node(tfdata, node, renamed_node, update_connections=False)
        # Go through each connection and rename
        for resource in list(tfdata["graphdict"][renamed_node]):
            variant = _connection_variant(resource, tfdata)
            if (
                variant
                and _node_type(resource) not in SPECIAL_RESOURCES
                and not _keeps_shared_name(resource, node, renamed_node, tfdata)
                and resource.split(".")[0] != node.split(".")[0]
            ):
                _rename_link(tfdata, renamed_node, resource, variant)
    return tfdata


def needs_multiple(resource: str, parent: str, tfdata: Dict[str, Any]) -> bool:
    """Determine if resource needs multiple numbered instances.

    Checks if a resource should be duplicated with numbered suffixes based
    on actual count values in metadata, parent counts, and resource type.

    Args:
        resource: Resource name to check
        parent: Parent resource name
        tfdata: Terraform data dictionary

    Returns:
        True if resource needs multiple instances
    """
    # Load provider-specific constants
    constants = _load_config_constants(tfdata)
    SPECIAL_RESOURCES = constants["SPECIAL_RESOURCES"]
    SHARED_SERVICES = constants["SHARED_SERVICES"]

    target_resource = (
        helpers.consolidated_node_check(resource, tfdata)
        if helpers.consolidated_node_check(resource, tfdata)
        and tfdata["meta_data"].get(resource)
        else resource
    )
    any_parent_has_count = helpers.any_parent_has_count(tfdata, resource)
    target_is_group = helpers.is_group(target_resource)
    count_value = tfdata["meta_data"].get(target_resource, {}).get("count")
    target_has_count = bool(count_value) and _parse_count_value(count_value) >= 1
    not_already_multiple = "~" not in target_resource
    no_special_handler = resource.split(".")[
        0
    ] not in SPECIAL_RESOURCES.keys() or helpers.is_group(resource)
    not_shared_service = resource.split(".")[0] not in SHARED_SERVICES
    if _is_type(resource, "FIREWALL_BOX_TYPES"):
        # parent may be a synthetic/consolidated node absent from original_metadata
        parent_count = tfdata["original_metadata"].get(parent, {}).get("count")
        security_group_with_count = (
            bool(parent_count) and _parse_count_value(parent_count) > 1
        )
    else:
        security_group_with_count = False
    has_variant = (
        helpers.check_variant(resource, tfdata["meta_data"][resource], tfdata)
        if resource in tfdata["meta_data"]
        else False
    )
    not_unique_resource = not _is_type(resource, "NEVER_NUMBERED_TYPES")
    if (
        (
            (target_is_group and target_has_count)
            or security_group_with_count
            or (any_parent_has_count and (has_variant or target_has_count))
            or (target_has_count and any_parent_has_count)
        )
        and not_already_multiple
        and no_special_handler
        and not_shared_service
        and not_unique_resource
    ):
        return True
    return False


def _load_handler_configs(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Load provider-specific handler configurations.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        RESOURCE_HANDLER_CONFIGS dict
    """
    provider = get_primary_provider_or_default(tfdata)
    module_name = f"modules.config.resource_handler_configs_{provider}"

    try:
        config_module = importlib.import_module(module_name)
        return getattr(config_module, "RESOURCE_HANDLER_CONFIGS", {})
    except ModuleNotFoundError as e:
        if e.name == module_name:
            # Provider simply has no handler config module
            return {}
        # An import inside an existing config module failed — surface it,
        # otherwise every special-resource handler is silently skipped
        raise


def _apply_transformations(
    tfdata: Dict[str, Any], config: Dict[str, Any]
) -> Dict[str, Any]:
    """Run a handler config's transformations, if it has any."""
    if "transformations" not in config:
        return tfdata
    return apply_transformation_pipeline(tfdata, config["transformations"])


def _apply_handler_function(
    tfdata: Dict[str, Any], config: Dict[str, Any]
) -> Dict[str, Any]:
    """Run a handler config's additional handler function, if it has one."""
    if "additional_handler_function" not in config:
        return tfdata
    handler_module = resource_handlers.get_handler_module(tfdata)
    return getattr(handler_module, config["additional_handler_function"])(tfdata)


def handle_special_resources(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Apply special processing for specific resource types.

    Executes config-driven transformations and additional handler functions.
    Supports hybrid approach with configurable execution order:
    - If 'transformations' exist: apply config-driven transformations
    - If 'additional_handler_function' exists: call Python function
    - 'handler_execution_order': "before" or "after" (default: "after")
      - "before": Run handler function BEFORE transformations
      - "after": Run handler function AFTER transformations (default)

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata after special processing
    """
    RESOURCE_HANDLER_CONFIGS = _load_handler_configs(tfdata)
    if not RESOURCE_HANDLER_CONFIGS:
        return tfdata

    resource_types = {_node_type(k) for k in tfdata["node_list"]}
    for resource_pattern, config in RESOURCE_HANDLER_CONFIGS.items():
        if not any(resource_pattern in t for t in resource_types):
            continue
        if config.get("handler_execution_order", "after") == "before":
            tfdata = _apply_handler_function(tfdata, config)
            tfdata = _apply_transformations(tfdata, config)
        else:
            tfdata = _apply_transformations(tfdata, config)
            tfdata = _apply_handler_function(tfdata, config)

    return tfdata


def _annotation_groups(tfdata: Dict[str, Any], logical_types: Set[str]) -> List[str]:
    """Logical groups declared in the annotations that are in the graph."""
    annotations = tfdata.get("annotations") or {}
    groups: List[str] = []
    for section in ("add", "connect"):
        entries = annotations.get(section) or {}
        if not isinstance(entries, (dict, list)):
            continue
        for name in entries:
            if (
                isinstance(name, str)
                and "*" not in name
                and helpers.get_no_module_name(name).split(".")[0] in logical_types
                and name in tfdata["graphdict"]
                and name not in groups
            ):
                groups.append(name)
    return groups


def handle_numbered_resources(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Apply the handler configs' ``numbered_transformations``.

    The same transformers as ``transformations``, run once every resource is
    numbered and in its subnet: for boxes that depend on which copy a
    resource is, such as the availability zone of each Azure VM.
    """
    types = {helpers.get_no_module_name(k).split(".")[0] for k in tfdata["node_list"]}
    for pattern, config in (_load_handler_configs(tfdata) or {}).items():
        steps = config.get("numbered_transformations")
        if steps and any(pattern in t for t in types):
            tfdata = apply_transformation_pipeline(tfdata, steps)
    return tfdata


def drop_links_to_unnumbered_names(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Remove links to the name a resource had before it was numbered.

    Once ``x.this`` is ``x.this[0]~1``, ``x.this[1]~2`` and so on, a link
    still naming ``x.this`` points at no node. It is never drawn, but it stays
    in exported graphs (issue #343). Runs after numbering and matching, which
    use such links to pair each copy with its own counterpart.
    """
    graph = tfdata["graphdict"]
    numbered = {helpers.without_own_index(node) for node in graph if "~" in node}
    for node, targets in graph.items():
        graph[node] = [t for t in targets if t in graph or t not in numbered]
    return tfdata


def group_repeated_types(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Put any type with many icons outside a network box in its own box.

    The full diagram draws every resource (constitution IV); a box per
    repeated type, joined to other boxes by one line, keeps it readable
    (QR-007). Runs once every resource is in its subnet or VPC: handlers run
    before reverse_relations and match_resources put resources there, so
    grouping earlier drew some in two boxes. User groups from terravision.yml
    are placed afterwards and take their members out of this box.
    """
    constants = _load_config_constants(tfdata)
    minimum = constants.get("REPEATED_TYPE_BOX_MINIMUM")
    logical = constants.get("LOGICAL_GROUP_NODES") or []
    if not minimum or not logical:
        return tfdata
    from modules import resource_transformers

    return resource_transformers.auto_group_by_type(
        tfdata, [], any_type_minimum=minimum, group_prefix=logical[0]
    )


def _boxes_around(box: str, boxes_holding: Callable[[str], List[str]]) -> Set[str]:
    """Every box around ``box``: the ones that hold it, those around them..."""
    found: Set[str] = set()
    pending = list(boxes_holding(box))
    while pending:
        outer = pending.pop()
        if outer not in found:
            found.add(outer)
            pending.extend(boxes_holding(outer))
    return found


def _boxes_besides(
    graph: Dict[str, List[str]], node: str, group: str, box_types: Set[str]
) -> List[str]:
    """The boxes that directly hold ``node``, other than ``group``."""
    return sorted(
        box
        for box in helpers.containers_of(graph, node)
        if box != group and _node_type(box) in box_types
    )


def _leave_automatic_groups(
    tfdata: Dict[str, Any],
    direct: Dict[str, List[str]],
    groups: List[str],
    logical_types: Set[str],
) -> Set[str]:
    """Take a user group's members out of automatic groups of the same kind.

    ``direct`` lists the boxes around each member and is updated. Returns the
    automatic groups that lost a member.
    """
    left: Set[str] = set()
    for member, boxes in direct.items():
        for box in list(boxes):
            if _node_type(box) in logical_types and box not in groups:
                helpers.safe_remove_connection(tfdata, box, member)
                boxes.remove(box)
                left.add(box)
    return left


def _nest_in_shared_box(
    graph: Dict[str, List[str]],
    group: str,
    direct: Dict[str, List[str]],
    box_types: Set[str],
) -> None:
    """Put a group in the innermost container common to all its members."""

    def around(box: str) -> Set[str]:
        return _boxes_around(box, lambda b: _boxes_besides(graph, b, group, box_types))

    if _boxes_besides(graph, group, group, box_types):
        return
    reach = [set(boxes).union(*map(around, boxes)) for boxes in direct.values()]
    common = set.intersection(*reach)
    if common:
        inner = max(sorted(common), key=lambda box: len(around(box)))
        graph[inner].append(group)


def _settle_members(
    tfdata: Dict[str, Any],
    group: str,
    members: List[str],
    direct: Dict[str, List[str]],
    box_types: Set[str],
) -> None:
    """Leave each member in one box: the group, or one the group is not inside."""
    graph = tfdata["graphdict"]
    enclosing = _boxes_around(
        group, lambda b: _boxes_besides(graph, b, group, box_types)
    )
    for member in members:
        outside = [box for box in direct[member] if box not in enclosing]
        if outside:
            helpers.safe_remove_connection(tfdata, group, member)
            click.echo(
                click.style(
                    f"  WARNING: {member} is not drawn in {group}: it sits in "
                    f"{outside[0]}, which {group} is not inside. Put only "
                    f"resources that share a container in one group.",
                    fg="yellow",
                )
            )
            continue
        for box in direct[member]:
            helpers.safe_remove_connection(tfdata, box, member)


def place_annotation_groups(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Make logical groups declared in terravision.yml hold their members.

    A logical group (``aws_group``, ``azurerm_group``, ``tv_gcp_logical_group``,
    listed per provider in LOGICAL_GROUP_NODES) is declared with ``add`` and
    given members with ``connect``. A node is drawn in one box only, so:

    - a member leaves any automatic group of the same kind (shared services,
      a group of same-type resources): user groups take precedence, and an
      automatic group left empty is removed;
    - a group the annotations did not place is put inside the innermost
      container that holds all its members (an Azure resource group, a VPC),
      and its members leave the containers around it, which still hold them
      through the group;
    - a member that also sits in a container outside the group (a subnet,
      when the group is at resource group level) stays there and leaves the
      group, with a warning, since it cannot be drawn in both.

    Runs after every other enrichment step, so it sees final containment.
    """
    constants = _load_config_constants(tfdata)
    logical_types = set(constants.get("LOGICAL_GROUP_NODES", []))
    groups = _annotation_groups(tfdata, logical_types)
    graph = tfdata["graphdict"]
    box_types = _box_types(tfdata)

    emptied: Set[str] = set()
    for group in groups:
        members = list(graph.get(group, []))
        if not members:
            continue
        direct = {m: _boxes_besides(graph, m, group, box_types) for m in members}
        emptied |= _leave_automatic_groups(tfdata, direct, groups, logical_types)
        _nest_in_shared_box(graph, group, direct, box_types)
        _settle_members(tfdata, group, members, direct, box_types)

    # An automatic group with nothing left in it, or one icon, is not drawn
    for container in sorted(emptied):
        if container in graph and not graph[container]:
            helpers.delete_node(tfdata, container)
        elif container in graph:
            _unbox_single(tfdata, container)
    return tfdata


def _unbox_single(tfdata: Dict[str, Any], box: str) -> None:
    """Draw the only member of an automatic group without the group's box."""
    graph = tfdata["graphdict"]
    members = graph.get(box, [])
    if len(members) != 1:
        return
    member = members[0]
    graph.setdefault(member, [])
    for holder in helpers.containers_of(graph, box):
        _link_once(graph, holder, member)
    helpers.delete_node(tfdata, box)


def dict_generator(
    indict: Any, pre: Optional[List[Any]] = None
) -> Generator[List[Any], None, None]:
    """Recursively traverse dictionary and yield all paths to leaf values.

    Generator that walks through nested dictionaries and lists, yielding
    the path to each leaf value as a list.

    Args:
        indict: Dictionary or value to traverse
        pre: Accumulated path prefix (used in recursion)

    Yields:
        List representing path to each leaf value
    """
    pre = pre[:] if pre else []
    if not isinstance(indict, dict):
        yield pre + [indict]
        return
    for key, value in indict.items():
        if isinstance(value, dict):
            yield from dict_generator(value, pre + [key])
        elif isinstance(value, (list, tuple)):
            for v in value:
                yield from dict_generator(v, pre + [key])
        else:
            yield pre + [key, value]


# Loop through every connected node that has a count >0 and add suffix ~i where i is the source node suffix
def add_number_suffix(
    i: int, check_multiple_resource: str, tfdata: Dict[str, Any]
) -> List[str]:
    """Add numbered suffix to resource connections.

    Creates numbered versions of connections (e.g., resource~1, resource~2)
    for resources with count > 1.

    Args:
        i: Suffix number to add
        check_multiple_resource: Resource name to process
        tfdata: Terraform data dictionary

    Returns:
        List of connections with appropriate numbered suffixes
    """
    if not helpers.list_of_dictkeys_containing(
        tfdata["graphdict"], check_multiple_resource
    ):
        return list()
    # Loop through each connection for this target resource

    new_list = list(tfdata["graphdict"][check_multiple_resource])
    for resource in list(tfdata["graphdict"][check_multiple_resource]):
        matching_resource_list = helpers.list_of_dictkeys_containing(
            tfdata["graphdict"], resource
        )
        for res in matching_resource_list:
            if (
                "~" in res
                and res.split("~")[1] == str(i)  # we have matching seq number suffix
                and res not in new_list
                and (
                    needs_multiple(
                        helpers.get_no_module_name(res),
                        check_multiple_resource,
                        tfdata,
                    )
                    or res in tfdata["graphdict"].keys()
                )
                and res not in tfdata["graphdict"][check_multiple_resource]
                and res not in new_list
            ):
                new_list.append(res)
                if resource in new_list:
                    new_list.remove(resource)
    return new_list


def _unnumbered_subnets(nodes: List[str]) -> List[str]:
    """The subnets among ``nodes`` not numbered themselves, in order."""
    return sorted(
        n for n in nodes if "_subnet" in n and "association" not in n and "~" not in n
    )


def _add_links(graph: Dict[str, List[str]], node: str, targets: List[str]) -> None:
    """Link ``node`` to each target it does not have yet."""
    graph[node].extend(t for t in targets if t not in graph[node])


def _give_sg_to_later_copies(graph: Dict[str, List[str]], node: str, sg: str) -> None:
    """Link ``node~2``, ``node~3``... to ``sg~2``, ``sg~3``... while both exist."""
    base, number = node.split("~")[0], 2
    while f"{base}~{number}" in graph and f"{sg}~{number}" in graph:
        _add_links(graph, f"{base}~{number}", [f"{sg}~{number}"])
        number += 1


def _sg_copies_for_subnet(
    graph: Dict[str, List[str]], sg: str, position: int, variants: List[str]
) -> List[str]:
    """The security group copy for the subnet at ``position``, if there is one.

    Only one that exists: each holds a specific numbered resource
    (fargate.ecs~1).
    """
    wanted = f"{sg}~{position + 1}"
    return [wanted] if wanted in graph else variants[position : position + 1]


def _number_sg_by_members(tfdata: Dict[str, Any], sg: str) -> None:
    """Replace a security group by a copy per numbered resource inside it."""
    graph = tfdata["graphdict"]
    for member in [m for m in graph[sg] if "~" in m]:
        graph[f"{sg}~{member.split('~')[1]}"] = [member]
        helpers.safe_remove_connection(tfdata, sg, member)
    parents = helpers.list_of_parents(graph, sg)
    variants = sorted(k for k in graph if k.startswith(sg + "~"))
    subnets = _unnumbered_subnets(parents)
    for node in parents:
        linked = helpers.safe_remove_connection(tfdata, node, sg)
        if linked and "~" in node:
            graph[node].append(f"{sg}~{node.split('~')[1]}")
        elif linked and node in subnets:
            position = subnets.index(node)
            _add_links(
                graph, node, _sg_copies_for_subnet(graph, sg, position, variants)
            )
        elif linked:
            _add_links(graph, node, variants)
        if "~1" in node:
            _give_sg_to_later_copies(graph, node, sg)
    helpers.delete_node(tfdata, sg, remove_from_connections=False)


def _number_sg_by_subnets(tfdata: Dict[str, Any], sg: str) -> None:
    """Give each subnet that shares a security group its own copy of it.

    Graphviz cannot draw one box inside several others.
    """
    graph = tfdata["graphdict"]
    parents = helpers.list_of_parents(graph, sg)
    subnets = _unnumbered_subnets(parents)
    if len(subnets) < 2:
        return
    # A child named before it was numbered stands for its copies, one a subnet
    children, copies = [], []
    for child in graph[sg]:
        numbered = sorted(k for k in graph if k.startswith(child + "~"))
        if child not in graph and numbered:
            copies.append(numbered)
        else:
            children.append(child)
    for position, subnet in enumerate(subnets):
        copy_name = f"{sg}~{position + 1}"
        graph[copy_name] = children + [c[min(position, len(c) - 1)] for c in copies]
        helpers.safe_remove_connection(tfdata, subnet, sg)
        _add_links(graph, subnet, [copy_name])
    variants = sorted(k for k in graph if k.startswith(sg + "~"))
    for parent in parents:
        if parent not in subnets and helpers.safe_remove_connection(tfdata, parent, sg):
            _add_links(graph, parent, variants)
    helpers.delete_node(tfdata, sg, remove_from_connections=False)


def _drop_redundant_sgs(tfdata: Dict[str, Any]) -> None:
    """Remove a security group whose members are all in a larger one."""
    graph = tfdata["graphdict"]
    groups = [
        s for s in graph if _is_type(s, "FIREWALL_GROUP_TYPES") and "rule" not in s
    ]
    for sg in groups:
        members = set(graph[sg])
        if members and any(
            other in graph and members < set(graph[other]) for other in groups
        ):
            helpers.delete_node(tfdata, sg)


def extend_sg_groups(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Extend security groups to match numbered resource instances.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with a copy of each security group per numbered
        resource it holds, or per subnet that shares it
    """
    graph = tfdata["graphdict"]
    for sg in [s for s in graph if _is_type(s, "FIREWALL_GROUP_TYPES")]:
        if "~" in sg:
            continue
        if any("~" in member for member in graph[sg]):
            _number_sg_by_members(tfdata, sg)
        else:
            _number_sg_by_subnets(tfdata, sg)
    _drop_redundant_sgs(tfdata)
    return tfdata


def _copy_for_parent(
    i: int, resource: str, parent: str, graph: Dict[str, List[str]]
) -> Optional[str]:
    """Which numbered copy of ``resource`` goes in ``parent`` at step ``i``.

    None when the parent is a subnet that gets another copy.
    """
    if "~" in parent:
        return f"{resource}~{parent.split('~')[1]}"
    if _is_type(parent, "SUBNET_TYPES"):
        # Only add the instance matching the subnet's position
        all_subnets = sorted(k for k in graph if _is_type(k, "SUBNET_TYPES"))
        if all_subnets.index(parent) != i:
            return None
    return f"{resource}~{i + 1}"


def _takes_copies(parent: str, meta_data: Dict[str, Any]) -> bool:
    """Whether a parent is one resource, not several, and not shared services."""
    base = parent.split("~")[0]
    if base not in meta_data or parent.startswith(
        _types_on_any_cloud("SHARED_GROUP_NAMES")
    ):
        return False
    count = meta_data[base].get("count")
    return not count or count == 1


def add_multiples_to_parents(
    i: int, resource: str, multi_resources: list, tfdata: dict
):
    """Put the ``i``-th numbered copy of a resource in the nodes that link to it.

    Some would be missed otherwise, having no count of their own.
    """
    graph = tfdata["graphdict"]
    if _is_type(resource, "NEVER_NUMBERED_TYPES"):
        return tfdata
    for parent in helpers.list_of_parents(graph, resource):
        # Skip synthetic TerraVision nodes (tv_ prefix) - they represent
        # logical groupings (zones, regions) not resources to be numbered
        if parent.startswith("tv_") or parent in multi_resources:
            continue
        copy_name = _copy_for_parent(i, resource, parent, graph)
        if (
            copy_name
            and _takes_copies(parent, tfdata["meta_data"])
            and copy_name not in graph[parent]
            and not ("cluster" in copy_name and "cluster" in parent)
        ):
            graph[parent].append(copy_name)
            helpers.safe_remove_connection(tfdata, parent, resource)
    return tfdata


def _parse_count_value(value) -> int:
    """Parse a count-like value to integer, handling both string and numeric types.

    Args:
        value: The value to parse (may be int, float, or string with quotes)

    Returns:
        Integer count value, or 1 if parsing fails
    """
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.replace('"', "").strip())
        except ValueError:
            return 1
    return 1


def _get_instance_count(metadata: Dict[str, Any]) -> int:
    """Determine the number of instances for a resource from its metadata.

    Checks count, max_capacity, and desired_count attributes in priority order.

    Args:
        metadata: Resource metadata dictionary

    Returns:
        Number of instances to create (minimum 1)
    """
    for attr in ("count", "min_capacity", "max_capacity", "desired_count"):
        value = metadata.get(attr)
        if value:
            return _parse_count_value(value)
    return 1


def _is_numbered_with_others(
    numbered_node: str, multi_resources: List[str], tfdata: Dict[str, Any]
) -> bool:
    """Whether a link's target is numbered only because its users are."""
    original_name = numbered_node.split("~")[0]
    return bool(
        "~" in numbered_node
        # Synthetic TerraVision nodes (tv_ prefix) represent logical
        # groupings (zones, regions), not resources to be numbered
        and not original_name.startswith("tv_")
        and original_name not in multi_resources
        and helpers.list_of_dictkeys_containing(tfdata["graphdict"], original_name)
        and not helpers.consolidated_node_check(original_name, tfdata)
    )


def _add_linked_copy(
    i: int, numbered_node: str, multi_resources: List[str], tfdata: Dict[str, Any]
) -> None:
    """Create the numbered node a new copy links to, with its original's links."""
    graph = tfdata["graphdict"]
    original_name = numbered_node.split("~")[0]
    if i == 0:
        if original_name in graph and original_name + "~1" not in graph:
            graph[numbered_node] = list(graph[original_name])
            add_multiples_to_parents(i, original_name, multi_resources, tfdata)
            helpers.delete_node(tfdata, original_name, remove_from_connections=False)
        return
    previous, current = f"{original_name}~{i}", f"{original_name}~{i + 1}"
    if previous in graph and numbered_node not in graph:
        graph[numbered_node] = list(graph[previous])
    elif graph.get(current):
        graph[numbered_node] = list(graph[current])
    add_multiples_to_parents(i, original_name, multi_resources, tfdata)


def _add_copy(
    i: int,
    resource: str,
    connections: List[str],
    multi_resources: List[str],
    tfdata: Dict[str, Any],
) -> None:
    """Create the ``i``-th numbered copy of a resource, counting from 0."""
    copy_name = f"{resource}~{i + 1}"
    tfdata["graphdict"][copy_name] = connections
    tfdata["meta_data"][copy_name] = copy.deepcopy(tfdata["meta_data"][resource])
    add_multiples_to_parents(i, resource, multi_resources, tfdata)

    # Create numbered instances for connections if needed. This is the copy's
    # own list: numbering a connection can add to it
    for numbered_node in connections:
        if _is_numbered_with_others(numbered_node, multi_resources, tfdata):
            _add_linked_copy(i, numbered_node, multi_resources, tfdata)


def handle_count_resources(
    multi_resources: List[str], tfdata: Dict[str, Any]
) -> Dict[str, Any]:
    """Create multiple node instances for resources with count > 1.

    Generates numbered resource instances (resource~1, resource~2, etc.)
    for resources with count, desired_count, or max_capacity attributes.

    Args:
        multi_resources: List of resources that need multiple instances
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with numbered resource instances
    """
    # Load provider-specific constants
    constants = _load_config_constants(tfdata)
    SHARED_SERVICES = constants["SHARED_SERVICES"]

    # A count read wrongly multiplies here into a graph no one can draw and
    # that takes hours to build, so stop first (TV_MAX_NODES, issue #294)
    helpers.check_node_budget(
        {r: _get_instance_count(tfdata["meta_data"][r]) for r in multi_resources},
        tfdata,
        "making count and for_each copies",
    )

    for resource in multi_resources:
        for i in range(_get_instance_count(tfdata["meta_data"][resource])):
            # Get connections with numbered suffixes
            connections = add_number_suffix(i + 1, resource, tfdata)
            if resource.split(".")[0] not in SHARED_SERVICES:
                _add_copy(i, resource, connections, multi_resources, tfdata)
    return tfdata


def _link_to_same_copy(tfdata: Dict[str, Any], node: str, target: str) -> None:
    """Point a numbered node at the target's copy with the same number."""
    graph = tfdata["graphdict"]
    same_copy = f"{target}~{node.split('~')[1]}"
    if same_copy in graph:
        _add_links(graph, node, [same_copy])
        helpers.safe_remove_connection(tfdata, node, target)


def _link_to_every_copy(tfdata: Dict[str, Any], node: str, target: str) -> None:
    """Link a node to the other copies of a numbered target."""
    graph = tfdata["graphdict"]
    base, number = target.split("~")[:2]
    copies = [f"{base}~{i}" for i in range(1, int(number) + 4)]
    _add_links(graph, node, [c for c in copies if c in graph])


def handle_singular_references(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Handle connections to single instances of numbered resources.

    Ensures numbered nodes connect to appropriately numbered instances
    of their dependencies.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with corrected singular references
    """
    # Load provider-specific constants
    constants = _load_config_constants(tfdata)
    SKIP_SINGULAR_EXPANSION = constants.get("SKIP_SINGULAR_EXPANSION", [])

    for node, connections in dict(tfdata["graphdict"]).items():
        # Subnets keep their specific numbered instances
        links_to_every_copy = helpers.consolidated_node_check(
            node, tfdata
        ) and not _is_type(node, "SUBNET_TYPES")
        for c in list(connections):
            if "~" not in c:
                if "~" in node:
                    _link_to_same_copy(tfdata, node, c)
            # If consolidated node, add all connections to node
            # Skip resources that are manually matched to subnets by suffix in their handlers
            elif links_to_every_copy and not any(
                skip_pattern in c for skip_pattern in SKIP_SINGULAR_EXPANSION
            ):
                _link_to_every_copy(tfdata, node, c)
    return tfdata


def _subnets_by_resource(graph: Dict[str, List[str]]) -> Dict[str, Set[str]]:
    """The subnets that hold each resource, for the resources in one."""
    resource_to_subnets: Dict[str, Set[str]] = {}
    for subnet, resources in graph.items():
        if _is_type(subnet, "SUBNET_TYPES"):
            for resource in resources:
                resource_to_subnets.setdefault(resource, set()).add(subnet)
    return resource_to_subnets


def cleanup_cross_subnet_connections(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Remove connections between numbered and unnumbered resources in different subnets.

    Prevents messy diagram rendering where numbered resources (e.g., redis~1, redis~2, redis~3)
    in different subnets all connect to the same unnumbered resource (e.g., Lambda function)
    that's only deployed in some subnets.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with cross-subnet connections removed
    """
    resource_to_subnets = _subnets_by_resource(tfdata["graphdict"])

    # For each numbered resource in a subnet, check its connections to unnumbered resources
    for resource_name, connections in list(tfdata["graphdict"].items()):
        source_subnets = resource_to_subnets.get(resource_name)
        if "~" not in resource_name or not source_subnets:
            continue

        for connection in list(connections):
            # Skip if the target is also numbered (those connections are handled
            # elsewhere) or is a special node (groups, shared services, etc.)
            if "~" in connection or _is_type(connection, "ZONE_AND_GROUP_TYPES"):
                continue
            # If the numbered resource and unnumbered resource don't share any common subnet,
            # remove the connection
            target_subnets = resource_to_subnets.get(connection)
            if target_subnets and source_subnets.isdisjoint(target_subnets):
                helpers.safe_remove_connection(tfdata, resource_name, connection)

    return tfdata


# Attributes that say how many of a resource there are; target_size is a GCP
# instance group manager's
_COUNT_ATTRIBUTES = (
    "count",
    "desired_count",
    "min_capacity",
    "max_capacity",
    "for_each",
    "target_size",
)


def _needs_numbering(node: str, tfdata: Dict[str, Any]) -> bool:
    """Whether a node stands for a counted resource not numbered yet."""
    # Skip synthetic TerraVision nodes (tv_ prefix) - they represent
    # logical groupings (zones, regions) not resources to be numbered
    if "~" in node or node.startswith("tv_"):
        return False
    metadata = tfdata["meta_data"].get(node) or {}
    return any(
        metadata.get(attribute) for attribute in _COUNT_ATTRIBUTES
    ) and not helpers.consolidated_node_check(node, tfdata)


def _link_to_numbered_copies(
    tfdata: Dict[str, Any], resource: str, copies: List[str]
) -> None:
    """Point every link to a resource at its numbered copies instead."""
    graph = tfdata["graphdict"]
    # Collect subnets that reference this resource BEFORE removing connections,
    # so positional mapping uses only relevant subnets (not all subnets in graph)
    referring_subnets = sorted(
        k
        for k in graph
        if k != resource
        and "_subnet" in k
        and "association" not in k
        and resource in graph[k]
    )
    for node in graph:
        if node == resource or not helpers.safe_remove_connection(
            tfdata, node, resource
        ):
            continue
        targets = copies
        if node in referring_subnets:
            # Only add the instance matching this subnet's position; with no
            # such instance, add all
            own_copy = f"{resource}~{referring_subnets.index(node) + 1}"
            targets = [own_copy] if own_copy in copies else copies
        _add_links(graph, node, targets)


def _replace_by_copies(
    tfdata: Dict[str, Any], resource: str, shared_services: List[str]
) -> None:
    """Take a counted resource out of the graph, leaving its numbered copies."""
    graph = tfdata["graphdict"]
    numbered_instances = sorted(k for k in graph if k.startswith(resource + "~"))
    if numbered_instances and resource in graph:
        graph[resource] = numbered_instances
        _link_to_numbered_copies(tfdata, resource, numbered_instances)
    if resource.split(".")[0] not in shared_services:
        helpers.delete_node(tfdata, resource, remove_from_connections=False)
    if resource in graph:
        return
    for parent in graph:
        if (
            not parent.startswith(_types_on_any_cloud("SHARED_GROUP_NAMES"))
            and "~" not in parent
        ):
            helpers.safe_remove_connection(tfdata, parent, resource)


def create_multiple_resources(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Main function to create multiple resource instances.

    Orchestrates the creation of numbered resource instances for all
    resources with count/for_each attributes.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with all multiple resource instances created
    """
    # Load provider-specific constants
    constants = _load_config_constants(tfdata)
    SHARED_SERVICES = constants["SHARED_SERVICES"]

    multi_resources = [n for n in tfdata["graphdict"] if _needs_numbering(n, tfdata)]

    # Create numbered instances
    tfdata = handle_count_resources(multi_resources, tfdata)

    # Fix singular references to numbered nodes
    tfdata = handle_singular_references(tfdata)

    # Remove cross-subnet connections between numbered and unnumbered resources
    tfdata = cleanup_cross_subnet_connections(tfdata)

    # Clean up original resource names but preserve connections to numbered instances
    for resource in multi_resources:
        _replace_by_copies(tfdata, resource, SHARED_SERVICES)

    # Clean up original security group nodes
    security_group_list = [
        k
        for k in tfdata["graphdict"]
        if _is_type(k, "FIREWALL_GROUP_TYPES") and "~" in k
    ]
    for security_group in security_group_list:
        check_original = security_group.split("~")[0]
        helpers.delete_node(tfdata, check_original, remove_from_connections=False)

    # Extend security groups for numbered instances
    tfdata = extend_sg_groups(tfdata)

    return tfdata


def _kept_successors(
    graphdict: Dict[str, List[str]],
    node: str,
    remove_types: Set[str],
    visited: Optional[Set[str]] = None,
) -> List[str]:
    """Follow connections through removable nodes to find kept endpoints."""
    visited = set() if visited is None else visited
    if node in visited:
        return []
    visited.add(node)
    result: List[str] = []
    for successor in graphdict.get(node, []):
        if _node_type(successor) in remove_types:
            result.extend(_kept_successors(graphdict, successor, remove_types, visited))
        else:
            result.append(successor)
    return result


def _links_past_removed(
    graphdict: Dict[str, List[str]],
    node: str,
    remove_types: Set[str],
    box_types: Set[str],
    grant_types: Set[str],
) -> List[str]:
    """A kept node's links, each removed target replaced by what it leads to.

    A kept box takes over a removed member's links only when that member
    is itself a box (a subnet or security group): its links are its
    contents. A removed leaf's links are where it points, not contents,
    so a box of IAM role policies must not fill up with whatever the
    policies grant access to (issue #318).

    Nor does a link lead on from a policy that names the node itself: the
    node is what the policy gives access to, not what uses it, and has
    nothing to do with whatever else the policy names (issue #394).
    """
    node_is_group = _node_type(node) in box_types
    links: List[str] = []
    for target in graphdict[node]:
        if _node_type(target) in grant_types and node in graphdict.get(target, []):
            continue
        if _node_type(target) not in remove_types:
            links.append(target)
        elif not node_is_group or _node_type(target) in box_types:
            links.extend(_kept_successors(graphdict, target, remove_types))
    return list(dict.fromkeys(links))


def _remove_types(
    graphdict: Dict[str, List[str]],
    remove_types: Set[str],
    box_types: Set[str],
    grant_types: Set[str],
) -> None:
    """Take every node of these types out, joining up what they connected."""
    had_members = {node for node, links in graphdict.items() if links}
    removed = [node for node in graphdict if _node_type(node) in remove_types]
    for node in graphdict:
        if _node_type(node) not in remove_types:
            graphdict[node] = _links_past_removed(
                graphdict, node, remove_types, box_types, grant_types
            )
    for node in removed:
        del graphdict[node]

    # A kept box whose members were all removed has nothing left to hold
    emptied = [
        node
        for node, links in graphdict.items()
        if not links and node in had_members and _node_type(node) in box_types
    ]
    for node in emptied:
        del graphdict[node]
        for links in graphdict.values():
            if node in links:
                links.remove(node)


def _merge_copies(graphdict: Dict[str, List[str]]) -> None:
    """Collapse numbered instances into a single resource.

    Strips both ~N (terravision suffix) and [N] (terraform count index), e.g.
    aws_nat_gateway.this[0]~1, aws_nat_gateway.this[1]~2 -> aws_nat_gateway.this
    """
    copies: Dict[str, List[str]] = {}
    for node in graphdict:
        copies.setdefault(_base_resource(node), []).append(node)

    for base, instances in copies.items():
        links = [link for instance in instances for link in graphdict[instance]]
        for instance in instances:
            if instance != base:
                del graphdict[instance]
        targets = dict.fromkeys(_base_resource(link) for link in links)
        targets.pop(base, None)
        graphdict[base] = list(targets)


def _link_compute_to_gateways(
    graphdict: Dict[str, List[str]], constants: Dict[str, Any]
) -> None:
    """Connect compute resources to gateway resources in the simplified graph.

    When networking groups (VPC/subnets) are removed, the implied relationship
    between compute (e.g. Fargate in private subnet) and gateways (e.g. NAT in
    public subnet) is lost. Restore it by directly connecting compute -> gateway.
    """
    gateway_types = constants.get("SIMPLIFIED_GATEWAY_TYPES", [])
    compute_types = constants.get("SIMPLIFIED_COMPUTE_TYPES", [])
    gateways = [node for node in graphdict if _node_type(node) in gateway_types]
    for node in graphdict:
        if _node_type(node) in compute_types:
            _add_links(graphdict, node, gateways)


def _tidy_shared_services(tfdata: Dict[str, Any], constants: Dict[str, Any]) -> None:
    """Leave only shared services in their box, one icon per type.

    Connection bridging may have replaced removed children (e.g. EIP) with
    their successors (e.g. IGW, NAT gateway). Remove any children that were
    themselves removed or that aren't shared service types.
    """
    graphdict = tfdata.get("graphdict", {})
    shared_group = f"{get_primary_provider_or_default(tfdata)}_group.shared_services"
    if shared_group not in graphdict:
        return
    shared_types = set(constants.get("SHARED_SERVICES", [])) - set(
        constants["SIMPLIFIED_REMOVE_NODES"]
    )
    graphdict[shared_group] = [
        child for child in graphdict[shared_group] if _node_type(child) in shared_types
    ]
    _collapse_box_by_type(tfdata, shared_group)


def simplify_graphdict(tfdata: Dict[str, Any]) -> None:
    """Remove networking group nodes from graphdict for simplified diagrams.

    Strips VPC, Subnet, Security Group, and other networking container nodes
    while preserving connectivity by bridging connections through removed nodes.
    For example, CloudFront -> VPC -> Subnet -> EC2 becomes CloudFront -> EC2.

    Mutates tfdata['graphdict'] in-place.

    Args:
        tfdata: Terraform data dictionary with graphdict and provider_detection
    """
    constants = _load_config_constants(tfdata)
    remove_types = set(constants.get("SIMPLIFIED_REMOVE_NODES", []))
    if not remove_types:
        return
    graphdict = tfdata.get("graphdict", {})
    box_types = _box_types(tfdata)

    # Read from the full graph, before anything is removed from it
    summaries = _count_summaries(graphdict, constants.get("SIMPLIFIED_SUMMARY", []))
    summary_links = _summary_links(graphdict, summaries, remove_types | box_types)
    summary_links += _internet_gateway_links(graphdict, constants)

    grant_types = set(constants.get("SIMPLIFIED_GRANT_TYPES", []))
    _remove_types(graphdict, remove_types, box_types, grant_types)
    _merge_copies(graphdict)
    _link_compute_to_gateways(graphdict, constants)
    _tidy_shared_services(tfdata, constants)

    _add_summaries(tfdata, summaries)
    # Counting leaves many of these boxes with one icon
    shared_box = f"{get_primary_provider_or_default(tfdata)}_group.shared_services"
    for box in dict.fromkeys([shared_box, *(s.get("box", "") for s, _ in summaries)]):
        _unbox_single(tfdata, box)
    for source, target in summary_links:
        source, target = _base_resource(source), _base_resource(target)
        if source in graphdict and target in graphdict:
            _link_once(graphdict, source, target)


def _everything_inside(
    graphdict: Dict[str, List[str]], children: List[str], box_types: Set[str]
) -> Set[str]:
    """These nodes and, for each that is a box, everything it holds."""
    inside: Set[str] = set()
    queue = list(children)
    while queue:
        node = queue.pop()
        if node in inside:
            continue
        inside.add(node)
        if _node_type(node) in box_types:
            queue.extend(graphdict.get(node, []))
    return inside


def _internet_gateway_links(
    graphdict: Dict[str, List[str]], constants: Dict[str, Any]
) -> List[Tuple[str, str]]:
    """Compute -> internet gateway lines for networks drawn without boxes.

    In the full diagram, compute in a VPC with an internet gateway is drawn
    in the same box as the gateway, which shows how it reaches the internet.
    Simplified mode removes the box, which left the gateway linked to
    nothing but the internet. Only for networks without a NAT gateway: those
    reach the internet through the NAT, linked by SIMPLIFIED_GATEWAY_TYPES.
    """
    igw_types = constants.get("SIMPLIFIED_INTERNET_GATEWAY_TYPES", [])
    nat_types = constants.get("SIMPLIFIED_GATEWAY_TYPES", [])
    box_types = set(constants.get("GROUP_NODES", []))
    compute_types = set(constants.get("SIMPLIFIED_COMPUTE_TYPES", [])) - box_types
    links: List[Tuple[str, str]] = []
    for children in graphdict.values():
        gateways = [c for c in children if _node_type(c) in igw_types]
        if not gateways:
            continue
        inside = _everything_inside(graphdict, children, box_types)
        if any(_node_type(n) in nat_types for n in inside):
            continue
        for node in sorted(inside):
            if _node_type(node) in compute_types:
                links.extend((node, gateway) for gateway in gateways)
    return links


def _summary_node(summary: Dict[str, Any]) -> str:
    """The pseudo-node a simplified-mode summary is drawn as."""
    return summary.get("node") or f"{summary['types'][0]}.summary"


# The summary that counts a resource, with its place in the list of summaries
_Owner = Tuple[int, Dict[str, Any]]


def _summary_owners(
    graphdict: Dict[str, List[str]], summaries: List[Tuple[Dict[str, Any], int]]
) -> Dict[str, _Owner]:
    """The summary each summarised resource is counted in."""
    owners: Dict[str, _Owner] = {}
    for position, (summary, _) in enumerate(summaries):
        types = set(summary.get("types", []))
        for node in graphdict:
            if _node_type(node) in types:
                owners[node] = (position, summary)
    return owners


def _summary_link(
    node: str, other: str, owners: Dict[str, _Owner], unlinked_types: Set[str]
) -> Optional[Tuple[str, str]]:
    """The line a summarised node's link to ``other`` is drawn as, if any."""
    if node not in owners:
        return None
    if other in owners:
        first, second = sorted((owners[node], owners[other]), key=lambda o: o[0])
        return _summary_node(first[1]), _summary_node(second[1])
    summary = owners[node][1]
    if summary.get("link_users") and _node_type(other) not in unlinked_types:
        return _summary_node(summary), other
    return None


def _summary_links(
    graphdict: Dict[str, List[str]],
    summaries: List[Tuple[Dict[str, Any], int]],
    unlinked_types: Set[str],
) -> List[Tuple[str, str]]:
    """Lines to keep when simplified mode draws a type as one counted icon.

    Summaries linked to each other are joined in the order they are listed
    (IAM roles -> IAM policies), and a summary marked ``link_users`` points
    at every kept resource linked to one of its members (the resources that
    assume the roles). Without them the counted icons float unconnected.
    ``unlinked_types`` are the types that get no such line: boxes, and what
    simplified mode removes.
    """
    owners = _summary_owners(graphdict, summaries)
    links: Dict[Tuple[str, str], None] = {}
    for source, targets in graphdict.items():
        for target in targets:
            for node, other in ((source, target), (target, source)):
                link = _summary_link(node, other, owners, unlinked_types)
                if link and link[0] != link[1]:
                    links[link] = None
    return list(links)


def _base_resource(name: str) -> str:
    """A resource's name without its copy number or count index.

    for_each keys stay: each key is a resource of its own.
    """
    return re.sub(r"\[\d+\]", "", name.split("~")[0])


def _count_summaries(
    graphdict: Dict[str, List[str]], summaries: List[Dict[str, Any]]
) -> List[Tuple[Dict[str, Any], int]]:
    """How many distinct resources each simplified-mode summary counts."""
    nodes = set(graphdict) | {n for links in graphdict.values() for n in links}
    counted = []
    for summary in summaries:
        types = set(summary.get("types", []))
        found = {
            _base_resource(n)
            for n in nodes
            if helpers.get_no_module_name(n).split(".")[0] in types
        }
        if found:
            counted.append((summary, len(found)))
    return counted


def _set_label(tfdata: Dict[str, Any], node: str, label: str) -> None:
    annotations = tfdata.setdefault("annotations", {})
    updates = annotations.setdefault("update", {})
    updates.setdefault(node, {})["label"] = label
    tfdata.setdefault("meta_data", {}).setdefault(node, {})


def _add_summaries(
    tfdata: Dict[str, Any], summaries: List[Tuple[Dict[str, Any], int]]
) -> None:
    """One icon per summarised type, with its count, in its box.

    Simplified mode leaves IAM out of the drawing, which then gave no sign
    that any roles or policies exist (issue #314).
    """
    graphdict = tfdata["graphdict"]
    for summary, count in summaries:
        node = _summary_node(summary)
        graphdict[node] = []
        _set_label(tfdata, node, f"{summary['label']} ×{count}")
        box = summary.get("box")
        if box:
            members = graphdict.setdefault(box, [])
            if node not in members:
                members.append(node)
            tfdata.setdefault("meta_data", {}).setdefault(box, {})


def _replace_members(
    graphdict: Dict[str, List[str]], members: List[str], node: str
) -> None:
    """Draw several nodes as one, with the links to and from all of them."""
    graphdict[node] = []
    for member in members:
        _add_links(graphdict, node, graphdict.pop(member, []))
    for source, links in graphdict.items():
        if any(m in links for m in members):
            kept = [t for t in links if t not in members]
            if node not in kept and source != node:
                kept.append(node)
            graphdict[source] = kept


def _collapse_box_by_type(tfdata: Dict[str, Any], box: str) -> None:
    """Draw several members of one type in a box as one icon with a count."""
    graphdict = tfdata["graphdict"]
    by_type: Dict[str, List[str]] = {}
    for member in graphdict.get(box, []):
        by_type.setdefault(_node_type(member), []).append(member)
    for resource_type, members in by_type.items():
        distinct = {_base_resource(m) for m in members}
        if len(distinct) < 2:
            continue
        node = f"{resource_type}.summary"
        label = helpers._service_type_label(f"{resource_type}.x")
        _set_label(tfdata, node, f"{label} ×{len(distinct)}")
        _replace_members(graphdict, members, node)


def innermost_listings(tfdata: Dict[str, Any]) -> Dict[str, List[str]]:
    """The graph to export, with each node listed only in its innermost box.

    A resource with a vpc_id that sits in a subnet is linked from both its
    subnet and its VPC. Drawing puts it in the subnet, but the Graph Format
    says a node sits in one container, so exported graphs failed their own
    validator (issue #232). Drop a node from any container that holds,
    directly or through nested boxes, another container listing the same
    node. The graph drawn from Terraform is not changed.

    Returns:
        A copy of tfdata["graphdict"]
    """
    graph = {node: list(links) for node, links in tfdata["graphdict"].items()}

    box_types = _box_types(tfdata)
    # The boxes holding each node, looked up once for all of them
    parents: Dict[str, List[str]] = {}
    for box in [node for node in graph if _node_type(node) in box_types]:
        for child in graph[box]:
            parents.setdefault(child, []).append(box)

    for node, boxes in parents.items():
        if len(boxes) < 2:
            continue
        around: Set[str] = set()
        for box in boxes:
            around |= _boxes_around(box, lambda b: parents.get(b, []))
        outer = [b for b in boxes if b in around]
        if len(outer) < len(boxes):
            for box in outer:
                graph[box] = [link for link in graph[box] if link != node]
    # Invented types under their public tv_ names (issue #255)
    return helpers.rename_nodes(graph, helpers.public_name)
