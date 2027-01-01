"""Graph maker module for TerraVision.

This module constructs the resource dependency graph from parsed Terraform data.
It handles relationship detection, node consolidation, resource variants, and
multiple resource instances (count/for_each). The graph structure is used for
diagram generation.
"""

import copy
import functools
import importlib
from typing import Dict, List, Any, Tuple, Generator, Optional, Set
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
    exact = [
        node
        for node in graphdict
        if "~" not in node
        and (
            node == original_resource
            or helpers.get_no_module_name(node) == original_resource
        )
    ]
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
            text = str(attr_value)
            found = set(re.findall(pattern["resource_pattern"], text))
            if pattern["resource_pattern"].startswith(r"\$\{"):
                loop = _FOR_IN + pattern["resource_pattern"][len(r"\$\{") :]
                found |= set(re.findall(loop, text))
            subnet_refs.setdefault(resource_key, set()).update(found)

        if resource_key not in resources_to_expand:
            resources_to_expand[resource_key] = (count, set())

        for assoc_attr in pattern["also_expand_attributes"]:
            assoc_value = instance_data.get(assoc_attr)
            if assoc_value:
                assoc_refs = extract_resource_references(
                    assoc_value, pattern["resource_pattern"]
                )
                resources_to_expand[resource_key][1].update(assoc_refs)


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

    for resources in all_resource.values():
        if not isinstance(resources, list):
            continue

        for resource_block in resources:
            for resource_type, instances in resource_block.items():
                if not isinstance(instances, dict):
                    continue

                matching_patterns = [
                    p for p in patterns if resource_type in p["resource_types"]
                ]
                for pattern in matching_patterns:
                    for instance_name, instance_data in instances.items():
                        # Inside a module the name is already the full
                        # address (module.x.<type>.<name>), which is the
                        # node's own name (issue #313)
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
    assoc_type = assoc_resource.split(".")[0]
    assoc_base = assoc_resource.split(".")[1] if "." in assoc_resource else ""
    if not assoc_base:
        return

    for node in graphdict.keys():
        if "~" in node:
            continue

        node_type = node.split(".")[0]
        node_base = node.split(".")[1] if "." in node else ""

        type_matches = (
            node_type == assoc_type
            or node_type in assoc_type
            or assoc_type in node_type
        )
        name_matches = assoc_base in node_base or node_base in assoc_base

        if name_matches and type_matches:
            if node not in meta_data:
                meta_data[node] = {}
            if not meta_data[node].get("count"):
                meta_data[node]["count"] = count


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
            if node not in meta_data:
                meta_data[node] = {}
            if not meta_data[node].get("count"):
                meta_data[node]["count"] = count

        for assoc_resource in associated_resources:
            _find_associated_node(assoc_resource, graphdict, meta_data, count)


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
        nodes = [
            n
            for n in graphdict
            if "~" not in n
            and (n == resource or helpers.get_no_module_name(n) == resource)
        ]
        for node in nodes:
            module = node[: len(node) - len(helpers.get_no_module_name(node))]
            for ref in refs:
                instances = [
                    n
                    for n in graphdict
                    if n.startswith(module + ref + "[")
                    and helpers.get_no_module_name(n).startswith(ref + "[")
                    and "~" not in n
                ]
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
    AUTO_ANNOTATIONS = [
        entry
        for entry in constants["AUTO_ANNOTATIONS"]
        if not any(
            isinstance(rule, dict) and rule.get("follow_forced_origin")
            for rule in entry.values()
        )
    ]
    GROUP_NODES = constants.get("GROUP_NODES", [])

    for n, connections in dict(tfdata["graphdict"]).items():
        node = helpers.get_no_module_name(n)
        # A container's list holds what is drawn inside it, not arrows, so
        # there is no direction to correct. Reversing it would pull a forced
        # origin (a state machine, say) out of a group the user put it in.
        if node.split(".")[0] in GROUP_NODES:
            continue
        reverse_dest = len([s for s in FORCED_DEST if node.startswith(s)]) > 0

        for c in list(connections):
            # Reverse if node is a forced destination
            if reverse_dest:
                if not tfdata["graphdict"].get(c):
                    tfdata["graphdict"][c] = list()
                if n not in tfdata["graphdict"][c]:
                    tfdata["graphdict"][c].append(n)
                helpers.safe_remove_connection(tfdata, n, c)

            # Reverse if connection is a forced origin
            # Skip reversal for synthetic grouping nodes (tv_ prefix) - these are
            # TerraVision-generated hierarchy nodes that should contain their children
            conn_origin_matches = [
                s
                for s in FORCED_ORIGIN
                if helpers.get_no_module_name(c).startswith(s)
                and node.split(".")[0] not in str(AUTO_ANNOTATIONS)
                and not node.startswith(
                    "tv_"
                )  # Don't reverse synthetic group containment
            ]
            reverse_origin = len(conn_origin_matches) > 0
            # When both source and connection are FORCED_ORIGIN, use list
            # ordering as priority: only reverse if the connection has a
            # higher index (lower priority) than the source node
            if reverse_origin:
                node_origin_matches = [s for s in FORCED_ORIGIN if node.startswith(s)]
                if node_origin_matches and conn_origin_matches:
                    n_idx = FORCED_ORIGIN.index(node_origin_matches[0])
                    c_idx = FORCED_ORIGIN.index(conn_origin_matches[0])
                    if c_idx <= n_idx:
                        reverse_origin = False
            if reverse_origin:
                if not tfdata["graphdict"].get(c):
                    tfdata["graphdict"][c] = list()
                if n not in tfdata["graphdict"][c]:
                    tfdata["graphdict"][c].append(n)
                helpers.safe_remove_connection(tfdata, n, c)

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
    matching = []

    # Normalize count.index references by removing the index placeholder
    # This allows ${resource.name[count.index].id} to match resource.name
    normalized_param = param.replace("[count.index]", "")

    # Handle list references (e.g., resource[0])
    if (
        re.search(r"\[\d+\]", normalized_param)
        and "[*]" not in normalized_param
        and normalized_param != "[]"
    ):
        # First try original logic: node name (without ~suffix) as substring of param.
        # This is naturally precise and handles non-module cases.
        for s in nodes:
            node_base = s.split("~")[0]
            if node_base in normalized_param and s not in matching:
                matching.append(s)

        # If no match found, try ref-in-node with module scoping.
        # This handles module-prefixed nodes where the param lacks the prefix
        # (e.g., param="${aws_route_table.public[0].id}" but node is
        # "module.vpc.aws_route_table.public[0]~1").
        if not matching:
            # Extract module prefix from source resource for scoping
            source_base = source_resource.split("~")[0]
            source_parts = source_base.split(".")
            module_prefix = (
                ".".join(source_parts[:-2]) + "."
                if "module." in source_base and len(source_parts) > 2
                else ""
            )

            extracted = helpers.extract_terraform_resource(normalized_param)
            for r in extracted:
                idx = normalized_param.find(r) + len(r)
                idx_match = re.match(r"\[\d+\]", normalized_param[idx:])
                ref = r + idx_match.group() if idx_match else r
                matching.extend(
                    [
                        s
                        for s in nodes
                        if ref in s
                        and s not in matching
                        and (not module_prefix or s.startswith(module_prefix))
                    ]
                )
    else:
        # Extract Terraform resource references from parameter
        extracted_resources_list = helpers.extract_terraform_resource(normalized_param)
        source_scope = helpers.module_address(source_resource)
        for r in extracted_resources_list:
            candidates = {
                s
                for s in nodes
                if (r in s or helpers.cleanup_curlies(r) in s) and s not in matching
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
                if scoped:
                    candidates = scoped
            matching.extend(candidates)

    return matching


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
    source_metadata = _resolved_metadata(source_node, tfdata)
    # Every concrete string the source resolved to - the haystack for rules 2 and 3
    source_values = {
        path[-1] for path in dict_generator(source_metadata) if _is_concrete(path[-1])
    }
    # Every string it carries, including the HCL expressions _is_concrete
    # rejects - the haystack for rule 1
    source_text = [
        path[-1]
        for path in dict_generator(source_metadata)
        if isinstance(path[-1], str)
    ]

    # 1. A reference naming the instance's own address. "${azurerm_x.y["k"].id}"
    #    identifies its target exactly, so it outranks every inference below.
    #    It ranks first because terravision plans against empty state, so on a
    #    greenfield plan - which is most of them - this is the only evidence
    #    that exists at all.
    by_reference = [
        candidate
        for candidate in candidates
        if any(candidate.split("~")[0] in value for value in source_text)
    ]
    if len(by_reference) == 1:
        return by_reference[0]

    # 2. Provider-assigned id, matched two ways because providers differ:
    #    - exact: AWS children carry an explicit pointer to the parent, so a
    #      subnet's vpc_id IS the vpc's id ("vpc-0prod"). ARNs do not nest.
    #    - prefix: Azure and GCP have no such pointer, but their ARM ids and
    #      self_links nest, so a subnet id of ".../virtualNetworks/vnet-sec/
    #      subnets/mgmt01" starts with its parent VNET's id.
    by_id = []
    for candidate in candidates:
        metadata = _resolved_metadata(candidate, tfdata)
        for attribute in ("id", "arn", "self_link"):  # most specific first
            identity = metadata.get(attribute)
            if not _is_concrete(identity):
                continue
            if identity in source_values or any(
                value.startswith(identity + "/") for value in source_values
            ):
                by_id.append(candidate)
                break
    if len(by_id) == 1:
        return by_id[0]

    # 3. Resource name, as recorded in the plan. This is the rule that does
    #    most of the real work: names are usually written in the config rather
    #    than assigned by the provider, so 92% of them are concrete against
    #    21% of ids.
    by_name = []
    for candidate in candidates:
        candidate_name = _resolved_metadata(candidate, tfdata).get("name")
        if _is_concrete(candidate_name) and candidate_name in source_values:
            by_name.append(candidate)
    if len(by_name) == 1:
        return by_name[0]

    # 4. Instance key. Last resort for greenfield plans where ids and names are
    #    still unknown; relies on the convention of nesting child keys under
    #    parent keys ("apps.web" under "apps"), so it ranks below real values.
    by_key = []
    for candidate in candidates:
        candidate_key = _foreach_key(candidate)
        if not candidate_key or not source_key:
            continue
        # "apps.web" nests under "apps"; "prod-web" under "prod"
        if candidate_key == source_key or any(
            source_key.startswith(candidate_key + separator) for separator in ".-/"
        ):
            by_key.append(candidate)
    if len(by_key) == 1:
        return by_key[0]

    return None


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


def scan_module_relationships(
    tfdata: Dict[str, Any], graphdict: Dict[str, List[str]]
) -> None:
    """Scan module-to-module relationships via output references and direct resource references."""
    if not tfdata.get("all_module"):
        return

    # Get provider prefixes and GROUP_NODES for multi-cloud support
    config = _get_provider_config(tfdata)
    constants = _load_config_constants(tfdata)
    provider_prefixes = config.PROVIDER_PREFIX  # e.g., ["aws_", "google_", "azurerm_"]
    GROUP_NODES = constants["GROUP_NODES"]

    # Build regex pattern for any provider resource (e.g., aws_|google_|azurerm_)
    provider_pattern = "|".join([p.replace("_", r"\_") for p in provider_prefixes])
    direct_ref_pattern = rf"module\.(\w+)\.({provider_pattern}\w+)\.(\w+)"

    for filepath, module_list in tfdata["all_module"].items():
        if not isinstance(module_list, list):
            continue
        for module_dict in module_list:
            if not isinstance(module_dict, dict):
                continue
            for module_name, module_metadata in module_dict.items():
                if not isinstance(module_metadata, dict):
                    continue

                # Find resources in this module
                module_resources = [
                    n
                    for n in tfdata["node_list"]
                    if n.startswith(f"module.{module_name}.")
                ]
                if not module_resources:
                    continue

                metadata_str = str(module_metadata)

                # Find direct resource references (e.g., module.s3_bucket.aws_s3_bucket.this)
                direct_refs = re.findall(direct_ref_pattern, metadata_str)
                for ref_module_name, resource_type, resource_name in set(direct_refs):
                    if ref_module_name == module_name:
                        continue
                    # Find matching resources in node_list
                    target_pattern = (
                        f"module.{ref_module_name}.{resource_type}.{resource_name}"
                    )
                    target_resources = [
                        n for n in tfdata["node_list"] if target_pattern in n
                    ]
                    # Create connections, excluding GROUP nodes
                    for origin in module_resources:
                        for dest in target_resources:
                            origin_type = helpers.get_no_module_name(origin).split(".")[
                                0
                            ]
                            dest_type = helpers.get_no_module_name(dest).split(".")[0]
                            if (
                                origin_type not in GROUP_NODES
                                and dest_type not in GROUP_NODES
                            ):
                                if (
                                    origin in graphdict
                                    and dest not in graphdict[origin]
                                ):
                                    add_connection(graphdict, origin, dest)

                # Find module output references (e.g., module.s3_bucket.bucket_id)
                module_output_refs = re.findall(r"module\.(\w+)\.(\w+)", metadata_str)
                for ref_module_name, output_name in set(module_output_refs):
                    if ref_module_name == module_name:
                        continue
                    # Skip if already handled as direct reference (starts with provider prefix)
                    if any(
                        output_name.startswith(prefix) for prefix in provider_prefixes
                    ):
                        continue
                    # Resolve output to actual resources
                    target_resources = resolve_module_output_to_resources(
                        ref_module_name, output_name, tfdata
                    )
                    # Create connections, excluding GROUP nodes
                    for origin in module_resources:
                        for dest in target_resources:
                            origin_type = helpers.get_no_module_name(origin).split(".")[
                                0
                            ]
                            dest_type = helpers.get_no_module_name(dest).split(".")[0]
                            if (
                                origin_type not in GROUP_NODES
                                and dest_type not in GROUP_NODES
                            ):
                                if (
                                    origin in graphdict
                                    and dest not in graphdict[origin]
                                ):
                                    add_connection(graphdict, origin, dest)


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

    if not data_source_meta:
        return tfdata

    # Scan all_resource for data.<type>.<name> references
    referenced = _find_referenced_data_sources(tfdata, data_source_meta)

    if not referenced:
        return tfdata

    # Inject referenced data sources as nodes
    injected = 0
    for node_name in referenced:
        if node_name not in tfdata["graphdict"]:
            tfdata["graphdict"][node_name] = list()
            tfdata["node_list"].append(node_name)
            if node_name in data_source_meta:
                meta = data_source_meta[node_name]
                meta["module"] = "main"
                meta["_data_source"] = True
                tfdata["meta_data"][node_name] = meta
            injected += 1

    if injected:
        click.echo(
            click.style(
                f"\nInjected {injected} data source(s) as diagram nodes",
                fg="white",
                bold=True,
            )
        )
        for node_name in sorted(referenced):
            if node_name in tfdata["graphdict"]:
                click.echo(f"   {node_name}")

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
    if not data_source_nodes:
        return

    tfgraph = tfdata.get("tfgraph", {})
    objects = tfgraph.get("objects", [])
    edges = tfgraph.get("edges", [])

    if not objects or not edges:
        return

    # VPC-type data sources should NOT create direct edges to resources.
    # VPC→resource relationships are mediated through subnets/AZs in the
    # diagram.  A ``vpc_id = data.aws_vpc.x.id`` reference is just an ID
    # lookup, not a parent-child relationship.
    _SKIP_DS_TYPES = _types_on_any_cloud("UNLINKED_DATA_SOURCE_TYPES")

    # Build gvid → name lookup from graph objects
    gvid_names: Dict[int, str] = {}
    for item in objects:
        gvid_names[item["_gvid"]] = str(item.get("name", item.get("label", "")))

    for edge in edges:
        head_name = gvid_names.get(edge["head"], "")
        tail_name = gvid_names.get(edge["tail"], "")

        # Identify data source nodes in the edge
        # tfgraph uses "data.<type>.<name>", graphdict uses "<type>.<name>"
        head_ds = None
        tail_ds = None
        if head_name.startswith("data."):
            stripped = head_name[len("data.") :]
            if stripped in data_source_nodes:
                head_ds = stripped
        if tail_name.startswith("data."):
            stripped = tail_name[len("data.") :]
            if stripped in data_source_nodes:
                tail_ds = stripped

        if not head_ds and not tail_ds:
            continue

        # Skip VPC-type data sources (ID lookups, not containment)
        if head_ds and head_ds.split(".")[0] in _SKIP_DS_TYPES:
            continue
        if tail_ds and tail_ds.split(".")[0] in _SKIP_DS_TYPES:
            continue

        # Edge semantics: tail depends on head
        # In graphdict: head (dependency) → [tail (dependent)]
        if head_ds:
            # Data source is the dependency; find managed resource (tail)
            matched = [k for k in tfdata["graphdict"] if k.startswith(tail_name)]
            for m in matched:
                if m not in tfdata["graphdict"].get(head_ds, []):
                    tfdata["graphdict"].setdefault(head_ds, []).append(m)

        if tail_ds:
            # Data source depends on a managed resource (head)
            matched = [k for k in tfdata["graphdict"] if k.startswith(head_name)]
            for m in matched:
                if tail_ds not in tfdata["graphdict"].get(m, []):
                    tfdata["graphdict"].setdefault(m, []).append(tail_ds)


def _synthesize_vpc_from_data_sources(tfdata: Dict[str, Any]) -> None:
    """Create a synthetic VPC node when data sources provide vpc_id but no VPC exists.

    Scans injected data source nodes (subnets, ALBs, etc.) for vpc_id metadata.
    If no aws_vpc node exists in the graph, creates one so the diagram has a
    container for VPC-scoped resources. Links injected subnets to the VPC.

    Args:
        tfdata: Terraform data dictionary (modified in place)
    """
    # Check if any aws_vpc already exists
    existing_vpcs = [k for k in tfdata["graphdict"] if _is_type(k, "NETWORK_TYPES")]
    if existing_vpcs:
        return

    # Collect vpc_id → subnet nodes from injected data sources
    vpc_subnets: Dict[str, List[str]] = {}
    for node_name, meta in tfdata.get("meta_data", {}).items():
        if not meta.get("_data_source"):
            continue
        vpc_id = meta.get("vpc_id", "")
        if not vpc_id or not isinstance(vpc_id, str):
            continue
        if node_name.startswith(_types_on_any_cloud("SUBNET_TYPES")):
            vpc_subnets.setdefault(vpc_id, []).append(node_name)

    if not vpc_subnets:
        return

    for vpc_id, subnets in vpc_subnets.items():
        # Create synthetic VPC node named after the vpc_id
        vpc_node = f"{_types_on_any_cloud('NETWORK_TYPES')[0]}{vpc_id}"
        if vpc_node in tfdata["graphdict"]:
            continue

        # Build VPC metadata — derive CIDR from subnets if possible
        vpc_meta: Dict[str, Any] = {
            "module": "main",
            "_data_source": True,
            "_synthetic": True,
            "id": vpc_id,
        }

        # Try to derive a VPC CIDR that encompasses all subnets
        subnet_cidrs = []
        for sn in subnets:
            sn_meta = tfdata.get("meta_data", {}).get(sn, {})
            cidr = sn_meta.get("cidr_block", "")
            if cidr:
                subnet_cidrs.append(cidr)

        if subnet_cidrs:
            try:
                import ipaddress

                networks = [ipaddress.ip_network(c, strict=False) for c in subnet_cidrs]
                # Use the first subnet's address with a /16 as a reasonable VPC CIDR
                first = networks[0]
                vpc_network = ipaddress.ip_network(
                    f"{first.network_address}/{min(first.prefixlen - 8, 16)}",
                    strict=False,
                )
                vpc_meta["cidr_block"] = str(vpc_network)
            except (ValueError, TypeError):
                pass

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
    # Build subnet_id → subnet_node lookup
    subnet_id_map: Dict[str, str] = {}
    for node_name in tfdata["graphdict"]:
        if not _is_type(node_name, "SUBNET_TYPES"):
            continue
        meta = tfdata.get("meta_data", {}).get(node_name, {})
        sid = meta.get("id", "")
        if sid:
            subnet_id_map[sid] = node_name

    if not subnet_id_map:
        return

    for node_name in data_source_nodes:
        if node_name not in tfdata["graphdict"]:
            continue
        # Skip subnet nodes themselves
        if _is_type(node_name, "SUBNET_TYPES"):
            continue
        meta = tfdata.get("meta_data", {}).get(node_name, {})
        # Collect candidate subnet IDs from metadata
        candidate_ids: List[str] = []
        subnet_id = meta.get("subnet_id", "")
        if subnet_id and isinstance(subnet_id, str):
            candidate_ids.append(subnet_id)
        subnets_list = meta.get("subnets", [])
        if isinstance(subnets_list, list):
            candidate_ids.extend(s for s in subnets_list if isinstance(s, str))
        # Match against known subnet nodes
        for sid in candidate_ids:
            if sid in subnet_id_map:
                sn_node = subnet_id_map[sid]
                if node_name not in tfdata["graphdict"].get(sn_node, []):
                    tfdata["graphdict"].setdefault(sn_node, []).append(node_name)
                break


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
        if resource not in tfdata["meta_data"].keys():
            res = resource.split("~")[0]
        else:
            res = resource
        res = helpers.without_own_index(res)
        if tfdata["meta_data"].get(res):
            resdata = copy.deepcopy(tfdata["meta_data"].get(res))
        elif tfdata["meta_data"].get(resource):
            resdata = copy.deepcopy(tfdata["meta_data"][resource])
        else:
            continue
        consolidated_name = helpers.consolidated_node_check(resource, tfdata)
        if consolidated_name:
            if not tfdata["meta_data"].get(consolidated_name):
                tfdata["graphdict"][consolidated_name] = list()
                tfdata["meta_data"][consolidated_name] = dict()
            # Track name mapping for HTML renderer (new_name → original_name)
            if "resource_name_map" not in tfdata:
                tfdata["resource_name_map"] = {}
            if resource != consolidated_name:
                tfdata["resource_name_map"][consolidated_name] = resource
                # Every name merged into the node, so annotations written
                # against the Terraform address still find it
                merged_into = tfdata.setdefault("consolidated_into", {})
                merged_into[resource] = consolidated_name
                merged_into.setdefault(resource.split("~")[0], consolidated_name)
            # Use deepcopy to avoid shared references between consolidated nodes
            merged_data = copy.deepcopy(tfdata["meta_data"][consolidated_name])
            merged_data.update(copy.deepcopy(resdata))
            tfdata["meta_data"][consolidated_name] = merged_data
            # Don't over-ride count values with 0 when merging
            if consolidated_name not in tfdata["graphdict"].keys():
                tfdata["graphdict"][consolidated_name] = list()
            # Merge connections using set union (deduplicates automatically)
            # BUT skip connections to resources that ALSO consolidate to the same target
            # (these are internal links within the consolidated group, not external connections)
            new_connections = set(tfdata["graphdict"][consolidated_name])
            for conn in tfdata["graphdict"][resource]:
                # Skip internal connections - where target also consolidates to same node
                conn_consolidates_to = helpers.consolidated_node_check(conn, tfdata)
                if conn_consolidates_to == consolidated_name:
                    # Both source and target consolidate to same node - skip internal link
                    continue
                new_connections.add(conn)
            tfdata["graphdict"][consolidated_name] = list(new_connections)
            # Only delete the original resource if it differs from the consolidated name;
            # otherwise we'd remove the node we just built.
            if resource != consolidated_name:
                helpers.delete_node(tfdata, resource, remove_from_connections=False)
            # del tfdata["meta_data"][res]
            connected_resource = consolidated_name
        else:
            connected_resource = resource
        for index, connection in enumerate(tfdata["graphdict"][connected_resource]):
            if helpers.consolidated_node_check(connection, tfdata):
                consolidated_connection = helpers.consolidated_node_check(
                    connection, tfdata
                )
                if consolidated_connection and consolidated_connection != connection:
                    if (
                        not consolidated_connection
                        in tfdata["graphdict"][connected_resource]
                        and connected_resource not in consolidated_connection
                    ):
                        tfdata["graphdict"][connected_resource][
                            index
                        ] = consolidated_connection
                    elif (
                        connected_resource in consolidated_connection
                        or consolidated_connection
                        in tfdata["graphdict"][connected_resource]
                    ):
                        tfdata["graphdict"][connected_resource].insert(index, "null")
                        if connection in tfdata["graphdict"][connected_resource]:
                            tfdata["graphdict"][connected_resource].remove(connection)
        if "null" in tfdata["graphdict"][connected_resource]:
            tfdata["graphdict"][connected_resource] = list(
                filter(lambda a: a != "null", tfdata["graphdict"][connected_resource])
            )

    return tfdata


def handle_variants(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Rename nodes based on resource variants.

    Applies variant suffixes to node names based on resource attributes
    (e.g., Lambda runtime, EC2 instance type) for better diagram clarity.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with variant node names
    """
    # Load provider-specific constants
    constants = _load_config_constants(tfdata)
    SPECIAL_RESOURCES = constants["SPECIAL_RESOURCES"]

    # Get provider config and prefixes
    provider = get_primary_provider_or_default(tfdata)
    config = _get_provider_config(tfdata)
    provider_prefixes = (
        config.PROVIDER_PREFIX
    )  # List of prefixes (e.g., ["azurerm_", "azuread_"])

    # Loop through all top level nodes and rename if variants exist
    for node in dict(tfdata["graphdict"]):
        node_title = helpers.get_no_module_name(node).split(".")[1]
        # Strip a trailing ~N suffix of any width (~2, ~10, ...)
        if "~" in node and node.rsplit("~", 1)[1].isdigit():
            node_name = node.split("~")[0]
        else:
            node_name = node
        # Check if resource belongs to current provider
        resource_name = helpers.get_no_module_name(node_name)
        is_provider_resource = any(
            resource_name.startswith(prefix) for prefix in provider_prefixes
        )
        if is_provider_resource:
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
            renamed_node = helpers.check_variant(node, metadata, tfdata)
        else:
            renamed_node = False
        if (
            renamed_node
            and helpers.get_no_module_name(node).split(".")[0]
            not in SPECIAL_RESOURCES.keys()
        ):
            renamed_node = renamed_node + "." + node_title
            helpers.rename_node(tfdata, node, renamed_node, update_connections=False)
        else:
            renamed_node = node
        # Go through each connection and rename
        for resource in list(tfdata["graphdict"][renamed_node]):
            variant_suffix = ""
            # Strip a trailing ~N suffix of any width (~2, ~10, ...)
            if "~" in resource and resource.rsplit("~", 1)[1].isdigit():
                connection_resource_name = resource.split("~")[0]
            else:
                connection_resource_name = resource
            # Check if connection resource belongs to current provider
            connection_name = helpers.get_no_module_name(connection_resource_name)
            is_provider_connection = any(
                connection_name.startswith(prefix) for prefix in provider_prefixes
            )
            if is_provider_connection and "." in resource:
                variant_suffix = helpers.check_variant(
                    resource, tfdata["meta_data"].get(connection_resource_name), tfdata
                )
                variant_label = resource.split(".")[1]
            # Build shared services group name based on provider
            shared_group_name = f"{provider}_group.shared_services"
            if (
                variant_suffix
                and helpers.get_no_module_name(resource).split(".")[0]
                not in SPECIAL_RESOURCES.keys()
                and not renamed_node.startswith(f"{provider}_group.shared")
                and (
                    shared_group_name not in tfdata["graphdict"]
                    or resource not in tfdata["graphdict"].get(shared_group_name, [])
                    or "~" in node
                )
                and resource.split(".")[0] != node.split(".")[0]
            ):
                new_list = list(tfdata["graphdict"][renamed_node])
                if resource in new_list:
                    new_list.remove(resource)
                node_title = resource.split(".")[1]
                new_variant_name = variant_suffix + "." + variant_label
                new_list.append(new_variant_name)
                tfdata["graphdict"][renamed_node] = new_list
                if resource in tfdata["meta_data"]:
                    tfdata["meta_data"][new_variant_name] = copy.deepcopy(
                        tfdata["meta_data"][resource]
                    )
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
    GROUP_NODES = constants["GROUP_NODES"]
    SPECIAL_RESOURCES = constants["SPECIAL_RESOURCES"]
    SHARED_SERVICES = constants["SHARED_SERVICES"]

    target_resource = (
        helpers.consolidated_node_check(resource, tfdata)
        if helpers.consolidated_node_check(resource, tfdata)
        and tfdata["meta_data"].get(resource)
        else resource
    )
    any_parent_has_count = helpers.any_parent_has_count(tfdata, resource)
    target_is_group = target_resource.split(".")[0] in GROUP_NODES
    count_value = tfdata["meta_data"].get(target_resource, {}).get("count")
    target_has_count = bool(count_value) and _parse_count_value(count_value) >= 1
    not_already_multiple = "~" not in target_resource
    no_special_handler = (
        resource.split(".")[0] not in SPECIAL_RESOURCES.keys()
        or resource.split(".")[0] in GROUP_NODES
    )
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

    resource_types = list(
        {helpers.get_no_module_name(k).split(".")[0] for k in tfdata["node_list"]}
    )

    for resource_pattern, config in RESOURCE_HANDLER_CONFIGS.items():
        matching = [s for s in resource_types if resource_pattern in s]

        if resource_pattern in resource_types or matching:
            # Get execution order preference (default: "after")
            execution_order = config.get("handler_execution_order", "after")

            has_transformations = "transformations" in config
            has_handler = "additional_handler_function" in config

            # Execute in configured order
            if execution_order == "before" and has_handler:
                # Step 1: Run handler function FIRST
                handler_module = resource_handlers.get_handler_module(tfdata)
                handler_func = getattr(
                    handler_module, config["additional_handler_function"]
                )
                tfdata = handler_func(tfdata)

                # Step 2: Apply transformations AFTER
                if has_transformations:
                    tfdata = apply_transformation_pipeline(
                        tfdata, config["transformations"]
                    )
            else:
                # Default: transformations first, then handler
                # Step 1: Apply config-driven transformations if present
                if has_transformations:
                    tfdata = apply_transformation_pipeline(
                        tfdata, config["transformations"]
                    )

                # Step 2: Apply additional handler function if present
                if has_handler:
                    handler_module = resource_handlers.get_handler_module(tfdata)
                    handler_func = getattr(
                        handler_module, config["additional_handler_function"]
                    )
                    tfdata = handler_func(tfdata)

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
    if not groups:
        return tfdata
    group_types = set(constants.get("GROUP_NODES", []))
    graph = tfdata["graphdict"]

    def node_type(node: str) -> str:
        return helpers.get_no_module_name(node).split(".")[0]

    def containers(node: str, group: str) -> List[str]:
        return sorted(
            parent
            for parent, children in graph.items()
            if node in children and parent != group and node_type(parent) in group_types
        )

    def ancestors(container: str, group: str) -> Set[str]:
        found: Set[str] = set()
        pending = [container]
        while pending:
            for parent in containers(pending.pop(), group):
                if parent not in found:
                    found.add(parent)
                    pending.append(parent)
        return found

    emptied: Set[str] = set()
    for group in groups:
        members = list(graph.get(group, []))
        if not members:
            continue
        direct = {m: containers(m, group) for m in members}

        # Automatic groups of the same kind give their members up
        for member in members:
            for container in list(direct[member]):
                if node_type(container) in logical_types and container not in groups:
                    helpers.safe_remove_connection(tfdata, container, member)
                    direct[member].remove(container)
                    emptied.add(container)

        # Nest the group in the innermost container common to all members
        if not containers(group, group):
            common: Optional[Set[str]] = None
            for member in members:
                reach = set(direct[member])
                for container in direct[member]:
                    reach |= ancestors(container, group)
                common = reach if common is None else common & reach
            if common:
                inner = max(sorted(common), key=lambda c: len(ancestors(c, group)))
                graph[inner].append(group)

        enclosing: Set[str] = set()
        for container in containers(group, group):
            enclosing |= {container} | ancestors(container, group)
        for member in members:
            outside = [c for c in direct[member] if c not in enclosing]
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
            for container in direct[member]:
                helpers.safe_remove_connection(tfdata, container, member)

    # An automatic group with nothing left in it is not drawn
    for container in sorted(emptied):
        if container in graph and not graph[container]:
            helpers.delete_node(tfdata, container)
    return tfdata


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
    if isinstance(indict, dict):
        for key, value in indict.items():
            if isinstance(value, dict):
                for d in dict_generator(value, pre + [key]):
                    yield d
            elif isinstance(value, list) or isinstance(value, tuple):
                for v in value:
                    for d in dict_generator(v, pre + [key]):
                        yield d
            else:
                yield pre + [key, value]
    else:
        yield pre + [indict]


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


def extend_sg_groups(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Extend security groups to match numbered resource instances.

    Creates numbered security group instances to match numbered resources
    they're associated with.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Updated tfdata with extended security groups
    """
    list_of_sgs = [
        s for s in tfdata["graphdict"] if _is_type(s, "FIREWALL_GROUP_TYPES")
    ]
    for sg in list_of_sgs:
        expanded = False
        for connection in list(tfdata["graphdict"][sg]):
            if "~" in connection and "~" not in sg:
                expanded = True
                suffixed_sg = sg + "~" + connection.split("~")[1]
                tfdata["graphdict"][suffixed_sg] = list([connection])
                helpers.safe_remove_connection(tfdata, sg, connection)
        if expanded:
            also_connected = helpers.list_of_parents(tfdata["graphdict"], sg)
            # Collect all numbered SG variants and referring subnets before modifying
            sg_variants = sorted(
                [k for k in tfdata["graphdict"] if k.startswith(sg + "~")]
            )
            referring_subnets = sorted(
                [
                    p
                    for p in also_connected
                    if "_subnet" in p and "association" not in p and "~" not in p
                ]
            )
            for node in also_connected:
                if "~" in node:
                    suffixed_sg = sg + "~" + node.split("~")[1]
                    if helpers.safe_remove_connection(tfdata, node, sg):
                        tfdata["graphdict"][node].append(suffixed_sg)
                    # check if other multiples of the node also have the relationship, if not, add it
                    if "~1" in node:
                        i = 2
                        next_node = node.split("~")[0] + "~" + str(i)
                        next_sg = sg + "~" + str(i)
                        while (
                            next_node in tfdata["graphdict"].keys()
                            and next_sg in tfdata["graphdict"].keys()
                        ):
                            if not next_sg in tfdata["graphdict"][next_node]:
                                tfdata["graphdict"][next_node].append(next_sg)
                            i = i + 1
                            next_node = node.split("~")[0] + "~" + str(i)
                            next_sg = sg + "~" + str(i)
                else:
                    # Update non-numbered parents (subnets, VPCs, etc.)
                    if not helpers.safe_remove_connection(tfdata, node, sg):
                        continue
                    if "_subnet" in node and "association" not in node and sg_variants:
                        # For subnets: positionally map to an existing SG variant.
                        # Only assign variants that already exist — don't fabricate
                        # new ones, since each variant's children are tied to a
                        # specific numbered instance (e.g. fargate.ecs~1).
                        try:
                            subnet_pos = referring_subnets.index(node)
                            matching_sg = sg + "~" + str(subnet_pos + 1)
                            if matching_sg in tfdata["graphdict"]:
                                if matching_sg not in tfdata["graphdict"][node]:
                                    tfdata["graphdict"][node].append(matching_sg)
                            elif subnet_pos < len(sg_variants):
                                # Fall back to the variant at this position
                                fallback = sg_variants[subnet_pos]
                                if fallback not in tfdata["graphdict"][node]:
                                    tfdata["graphdict"][node].append(fallback)
                            # else: no matching variant — subnet doesn't get this SG
                        except (ValueError, IndexError):
                            for variant in sg_variants:
                                if variant not in tfdata["graphdict"][node]:
                                    tfdata["graphdict"][node].append(variant)
                    else:
                        # For non-subnet parents: add all SG variants
                        for variant in sg_variants:
                            if variant not in tfdata["graphdict"][node]:
                                tfdata["graphdict"][node].append(variant)
            helpers.delete_node(tfdata, sg, remove_from_connections=False)
        elif "~" not in sg:
            # SG has no numbered children but may be shared across multiple subnets.
            # Graphviz can't render a group inside multiple parent clusters,
            # so create per-subnet copies.
            parents = helpers.list_of_parents(tfdata["graphdict"], sg)
            referring_subnets = sorted(
                [
                    p
                    for p in parents
                    if "_subnet" in p and "association" not in p and "~" not in p
                ]
            )
            if len(referring_subnets) > 1:
                children = list(tfdata["graphdict"][sg])
                # Resolve dangling plain names to their for_each/numbered
                # variants so each subnet copy gets the correct child.
                resolved_children = []
                expandable = []
                for child in children:
                    variants = sorted(
                        [
                            k
                            for k in tfdata["graphdict"]
                            if k != child and k.startswith(child)
                        ]
                    )
                    if child not in tfdata["graphdict"] and variants:
                        expandable.append((child, variants))
                    else:
                        resolved_children.append(child)
                for idx, subnet in enumerate(referring_subnets):
                    suffixed_sg = sg + "~" + str(idx + 1)
                    sg_children = list(resolved_children)
                    # Distribute expanded variants across subnets positionally
                    for _plain, variants in expandable:
                        if idx < len(variants):
                            sg_children.append(variants[idx])
                        elif variants:
                            sg_children.append(variants[-1])
                    tfdata["graphdict"][suffixed_sg] = sg_children
                    helpers.safe_remove_connection(tfdata, subnet, sg)
                    if suffixed_sg not in tfdata["graphdict"][subnet]:
                        tfdata["graphdict"][subnet].append(suffixed_sg)
                # Update non-subnet parents to reference all new variants
                sg_variants = sorted(
                    [k for k in tfdata["graphdict"] if k.startswith(sg + "~")]
                )
                for parent in parents:
                    if parent in referring_subnets:
                        continue
                    if helpers.safe_remove_connection(tfdata, parent, sg):
                        for variant in sg_variants:
                            if variant not in tfdata["graphdict"][parent]:
                                tfdata["graphdict"][parent].append(variant)
                helpers.delete_node(tfdata, sg, remove_from_connections=False)

    # Clean up redundant SG copies: if an SG's children are all already
    # contained by another SG in the same subnet, the duplicate is noise.
    all_sgs = [
        s
        for s in list(tfdata["graphdict"])
        if _is_type(s, "FIREWALL_GROUP_TYPES") and "rule" not in s
    ]
    for sg in all_sgs:
        if sg not in tfdata["graphdict"]:
            continue
        sg_children = set(tfdata["graphdict"][sg])
        if not sg_children:
            continue
        # Find any other SG that fully covers this SG's children
        for other_sg in all_sgs:
            if other_sg == sg or other_sg not in tfdata["graphdict"]:
                continue
            other_children = set(tfdata["graphdict"][other_sg])
            if sg_children.issubset(other_children) and len(other_children) > len(
                sg_children
            ):
                # other_sg fully contains this SG's children plus more (rules).
                # This SG is a redundant subset — remove it.
                helpers.delete_node(tfdata, sg)
                break

    return tfdata


def add_multiples_to_parents(
    i: int, resource: str, multi_resources: list, tfdata: dict
):
    parents_list = helpers.list_of_parents(tfdata["graphdict"], resource)
    # Add numbered name to all original parents which may have been missed due to no count property
    for parent in parents_list:
        # Skip synthetic TerraVision nodes (tv_ prefix) - they represent
        # logical groupings (zones, regions) not resources to be numbered
        if parent.startswith("tv_"):
            continue
        if parent not in multi_resources:
            if "~" in parent:
                # We have a suffix so check it matches the i count
                existing_suffix = parent.split("~")[1]
                if existing_suffix == str(i + 1):
                    suffixed_name = resource + "~" + str(i + 1)
                else:
                    suffixed_name = resource + "~" + existing_suffix
            else:
                # For subnets without ~ suffix: only add the instance matching the subnet's position
                if _is_type(parent, "SUBNET_TYPES"):
                    # Get all subnets sorted to determine position
                    all_subnets = sorted(
                        [k for k in tfdata["graphdict"] if _is_type(k, "SUBNET_TYPES")]
                    )
                    try:
                        subnet_position = all_subnets.index(parent) + 1
                        # Only add if this numbered instance matches the subnet's position
                        if subnet_position == i + 1:
                            suffixed_name = resource + "~" + str(i + 1)
                        else:
                            # Skip this subnet - it should get a different numbered instance
                            continue
                    except (ValueError, IndexError):
                        # Fallback: add instance to this subnet
                        suffixed_name = resource + "~" + str(i + 1)
                else:
                    # Non-subnet parent: add numbered instance normally
                    suffixed_name = resource + "~" + str(i + 1)
            if (
                parent.split("~")[0] in tfdata["meta_data"].keys()
                and (
                    not tfdata["meta_data"][parent.split("~")[0]].get("count")
                    or tfdata["meta_data"][parent.split("~")[0]].get("count") == 1
                )
                and not parent.startswith(_types_on_any_cloud("SHARED_GROUP_NAMES"))
                and not suffixed_name in tfdata["graphdict"][parent]
                and not ("cluster" in suffixed_name and "cluster" in parent)
                and not _is_type(resource, "NEVER_NUMBERED_TYPES")
            ):
                tfdata["graphdict"][parent].append(suffixed_name)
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

    # Process each resource with count attribute
    for resource in multi_resources:
        # Determine number of instances to create
        max_i = _get_instance_count(tfdata["meta_data"][resource])

        # Create numbered instances
        for i in range(max_i):
            # Get connections with numbered suffixes
            resource_i = add_number_suffix(i + 1, resource, tfdata)
            not_shared_service = resource.split(".")[0] not in SHARED_SERVICES

            if not_shared_service:
                # Create numbered node instance
                tfdata["graphdict"][resource + "~" + str(i + 1)] = resource_i
                tfdata["meta_data"][resource + "~" + str(i + 1)] = copy.deepcopy(
                    tfdata["meta_data"][resource]
                )
                tfdata = add_multiples_to_parents(i, resource, multi_resources, tfdata)

                # Create numbered instances for connections if needed
                for numbered_node in resource_i:
                    original_name = numbered_node.split("~")[0]
                    # Skip synthetic TerraVision nodes (tv_ prefix) - they represent
                    # logical groupings (zones, regions) not resources to be numbered
                    is_synthetic_node = original_name.startswith("tv_")
                    if (
                        "~" in numbered_node
                        and helpers.list_of_dictkeys_containing(
                            tfdata["graphdict"], original_name
                        )
                        and original_name not in multi_resources
                        and not helpers.consolidated_node_check(original_name, tfdata)
                        and not is_synthetic_node
                    ):
                        # Handle first instance
                        if i == 0:
                            if (
                                original_name in tfdata["graphdict"].keys()
                                and original_name + "~1"
                                not in tfdata["graphdict"].keys()
                            ):
                                tfdata["graphdict"][numbered_node] = list(
                                    tfdata["graphdict"][original_name]
                                )
                                tfdata = add_multiples_to_parents(
                                    i, original_name, multi_resources, tfdata
                                )
                                helpers.delete_node(
                                    tfdata,
                                    original_name,
                                    remove_from_connections=False,
                                )
                        else:
                            if (original_name + "~" + str(i)) in tfdata[
                                "graphdict"
                            ] and numbered_node not in tfdata["graphdict"]:
                                tfdata["graphdict"][numbered_node] = list(
                                    tfdata["graphdict"][original_name + "~" + str(i)]
                                )
                            elif tfdata["graphdict"].get(
                                original_name + "~" + str(i + 1)
                            ):
                                tfdata["graphdict"][numbered_node] = list(
                                    tfdata["graphdict"][
                                        original_name + "~" + str(i + 1)
                                    ]
                                )
                            tfdata = add_multiples_to_parents(
                                i, original_name, multi_resources, tfdata
                            )
    return tfdata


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
        for c in list(connections):
            if "~" in node and not "~" in c:
                suffix = node.split("~")[1]
                suffixed_node = f"{c}~{suffix}"
                if suffixed_node in tfdata["graphdict"]:
                    if suffixed_node not in tfdata["graphdict"][node]:
                        tfdata["graphdict"][node].append(suffixed_node)
                    helpers.safe_remove_connection(tfdata, node, c)
            # If consolidated node, add all connections to node
            # Skip resources that are manually matched to subnets by suffix in their handlers
            # Also skip if node is a subnet - subnets should keep their specific numbered instances
            if (
                "~" in c
                and helpers.consolidated_node_check(node, tfdata)
                and not _is_type(node, "SUBNET_TYPES")
            ):
                # Check if connection should skip automatic expansion
                should_skip = any(
                    skip_pattern in c for skip_pattern in SKIP_SINGULAR_EXPANSION
                )
                if should_skip:
                    continue

                for i in range(1, int(c.split("~")[1]) + 4):
                    suffixed_node = f"{c.split('~')[0]}~{i}"
                    if (
                        suffixed_node in tfdata["graphdict"]
                        and suffixed_node not in tfdata["graphdict"][node]
                    ):
                        tfdata["graphdict"][node].append(suffixed_node)
    return tfdata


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
    # Get all subnets and build a map of which resources are in which subnet
    subnets = [n for n in tfdata["graphdict"] if _is_type(n, "SUBNET_TYPES")]
    resource_to_subnets = {}  # Maps resource name to list of subnets containing it

    for subnet in subnets:
        for resource in tfdata["graphdict"].get(subnet, []):
            if resource not in resource_to_subnets:
                resource_to_subnets[resource] = []
            resource_to_subnets[resource].append(subnet)

    # For each numbered resource, check its connections to unnumbered resources
    for resource_name, connections in list(tfdata["graphdict"].items()):
        if "~" not in resource_name:
            continue  # Skip unnumbered resources

        # Get the subnets this numbered resource is in
        source_subnets = resource_to_subnets.get(resource_name, [])
        if not source_subnets:
            continue

        # Check each connection
        for connection in list(connections):
            # Skip if the target is also numbered (those connections are handled elsewhere)
            if "~" in connection:
                continue

            # Skip if the connection is a special node (groups, shared services, etc.)
            if _is_type(connection, "ZONE_AND_GROUP_TYPES"):
                continue

            # Get the subnets the target resource is in
            target_subnets = resource_to_subnets.get(connection, [])

            # If the numbered resource and unnumbered resource don't share any common subnet,
            # remove the connection
            if target_subnets and not set(source_subnets) & set(target_subnets):
                helpers.safe_remove_connection(tfdata, resource_name, connection)

    return tfdata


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

    # Identify resources with count/for_each attributes
    # Skip synthetic TerraVision nodes (tv_ prefix) - they represent
    # logical groupings (zones, regions) not resources to be numbered
    multi_resources = [
        n
        for n in tfdata["graphdict"]
        if (
            "~" not in n
            and not n.startswith("tv_")  # Skip synthetic nodes
            and tfdata["meta_data"].get(n)
            and (
                tfdata["meta_data"][n].get("count")
                or tfdata["meta_data"][n].get("desired_count")
                or tfdata["meta_data"][n].get("min_capacity")
                or tfdata["meta_data"][n].get("max_capacity")
                or tfdata["meta_data"][n].get("for_each")
                or tfdata["meta_data"][n].get("target_size")  # GCP IGM target_size
            )
            and not helpers.consolidated_node_check(n, tfdata)
        )
    ]

    # Create numbered instances
    tfdata = handle_count_resources(multi_resources, tfdata)

    # Fix singular references to numbered nodes
    tfdata = handle_singular_references(tfdata)

    # Remove cross-subnet connections between numbered and unnumbered resources
    tfdata = cleanup_cross_subnet_connections(tfdata)

    # Clean up original resource names but preserve connections to numbered instances
    for resource in multi_resources:
        # Find all numbered instances of this resource
        numbered_instances = sorted(
            [k for k in tfdata["graphdict"].keys() if k.startswith(resource + "~")]
        )

        # If numbered instances exist, update original to point to them
        if numbered_instances and resource in tfdata["graphdict"]:
            tfdata["graphdict"][resource] = numbered_instances

            # Collect subnets that reference this resource BEFORE removing connections,
            # so positional mapping uses only relevant subnets (not all subnets in graph)
            referring_subnets = sorted(
                [
                    k
                    for k in tfdata["graphdict"].keys()
                    if k != resource
                    and "_subnet" in k
                    and "association" not in k
                    and resource in tfdata["graphdict"].get(k, [])
                ]
            )

            # Update any nodes that point to this resource to point to numbered instances instead
            for node in list(tfdata["graphdict"].keys()):
                if node != resource and helpers.safe_remove_connection(
                    tfdata, node, resource
                ):
                    # For subnets: only add the numbered instance matching the subnet's position
                    if "_subnet" in node and "association" not in node:
                        try:
                            # Use position among subnets that actually reference this resource
                            subnet_position = referring_subnets.index(node) + 1
                            # Only add the instance matching this subnet's position
                            matching_inst = f"{resource}~{subnet_position}"
                            if matching_inst in numbered_instances:
                                if matching_inst not in tfdata["graphdict"][node]:
                                    tfdata["graphdict"][node].append(matching_inst)
                            else:
                                # Position valid but no matching instance: add all
                                for inst in numbered_instances:
                                    if inst not in tfdata["graphdict"][node]:
                                        tfdata["graphdict"][node].append(inst)
                        except (ValueError, IndexError):
                            # Fallback: add all instances if position can't be determined
                            for inst in numbered_instances:
                                if inst not in tfdata["graphdict"][node]:
                                    tfdata["graphdict"][node].append(inst)
                    else:
                        # For non-subnet nodes: add all numbered instances
                        for inst in numbered_instances:
                            if inst not in tfdata["graphdict"][node]:
                                tfdata["graphdict"][node].append(inst)

            # Delete the original resource after updating references
            if resource.split(".")[0] not in SHARED_SERVICES:
                helpers.delete_node(tfdata, resource, remove_from_connections=False)

        # Remove original resource if not shared service and no numbered instances to link to
        elif (
            helpers.list_of_dictkeys_containing(tfdata["graphdict"], resource)
            and resource.split(".")[0] not in SHARED_SERVICES
        ):
            helpers.delete_node(tfdata, resource, remove_from_connections=False)

        # Remove from parent connections
        if resource not in tfdata["graphdict"]:
            parents_list = helpers.list_of_parents(tfdata["graphdict"], resource)
            for parent in parents_list:
                if (
                    not parent.startswith(_types_on_any_cloud("SHARED_GROUP_NAMES"))
                    and "~" not in parent
                ):
                    helpers.safe_remove_connection(tfdata, parent, resource)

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

    def _should_remove(resource_name: str) -> bool:
        base_name = helpers.get_no_module_name(resource_name)
        if not base_name:
            return False
        return base_name.split(".")[0] in remove_types

    def _resolve_successors(node, visited=None):
        """Follow connections through removable nodes to find kept endpoints."""
        if visited is None:
            visited = set()
        if node in visited:
            return []
        visited.add(node)
        result = []
        for successor in graphdict.get(node, []):
            if _should_remove(successor):
                result.extend(_resolve_successors(successor, visited))
            else:
                result.append(successor)
        return result

    summaries = _count_summaries(graphdict, constants.get("SIMPLIFIED_SUMMARY", []))
    nodes_to_remove = {k for k in graphdict if _should_remove(k)}
    gateway_types = set(constants.get("SIMPLIFIED_GATEWAY_TYPES", []))

    def _is_gateway(resource_name: str) -> bool:
        base_name = helpers.get_no_module_name(resource_name)
        if not base_name:
            return False
        return base_name.split(".")[0] in gateway_types

    compute_types = set(constants.get("SIMPLIFIED_COMPUTE_TYPES", []))

    def _is_compute(resource_name: str) -> bool:
        base_name = helpers.get_no_module_name(resource_name)
        if not base_name:
            return False
        return base_name.split(".")[0] in compute_types

    group_types = set(constants.get("GROUP_NODES", []))
    had_members = {k for k, v in graphdict.items() if v}

    def _is_group(resource_name: str) -> bool:
        base_name = helpers.get_no_module_name(resource_name)
        return bool(base_name) and base_name.split(".")[0] in group_types

    summary_links = _summary_links(graphdict, summaries, nodes_to_remove, _is_group)
    summary_links += _internet_gateway_links(
        graphdict,
        set(constants.get("SIMPLIFIED_INTERNET_GATEWAY_TYPES", [])),
        gateway_types,
        _is_group,
        _is_compute,
    )

    # Bridge connections: for kept nodes pointing to a removed node,
    # replace with the removed node's resolved (non-removed) successors.
    # A kept box takes over a removed member's links only when that member
    # is itself a box (a subnet or security group): its links are its
    # contents. A removed leaf's links are where it points, not contents,
    # so a box of IAM role policies must not fill up with whatever the
    # policies grant access to (issue #318).
    for key in graphdict:
        if key in nodes_to_remove:
            continue
        key_is_group = _is_group(key)
        new_connections = []
        for conn in graphdict[key]:
            if _should_remove(conn):
                if key_is_group and not _is_group(conn):
                    continue
                for resolved in _resolve_successors(conn):
                    if resolved not in new_connections:
                        new_connections.append(resolved)
            else:
                if conn not in new_connections:
                    new_connections.append(conn)
        graphdict[key] = new_connections

    # Remove the group nodes themselves
    for node in nodes_to_remove:
        del graphdict[node]

    # A kept box whose members were all removed has nothing left to hold
    for node in [k for k, v in graphdict.items() if not v and _is_group(k)]:
        if node in had_members:
            del graphdict[node]
            for links in graphdict.values():
                if node in links:
                    links.remove(node)

    # Collapse numbered instances into a single resource.
    # Strip both ~N (terravision suffix) and [N] (terraform count index).
    # e.g. aws_nat_gateway.this[0]~1, aws_nat_gateway.this[1]~2 -> aws_nat_gateway.this
    def _base_name(name: str) -> str:
        """Strip [N] terraform indices and ~N terravision suffixes."""
        name = name.split("~")[0]
        return re.sub(r"\[\d+\]", "", name)

    # Group all keys by their simplified base name
    base_groups: Dict[str, list] = {}
    for node in list(graphdict.keys()):
        base = _base_name(node)
        base_groups.setdefault(base, []).append(node)

    for base, instances in base_groups.items():
        if len(instances) == 1 and instances[0] == base:
            continue  # Already a clean base name, nothing to collapse
        # Merge all connections from instances into the base
        merged_connections: list = []
        for inst in instances:
            for conn in graphdict.get(inst, []):
                conn_base = _base_name(conn)
                if conn_base not in merged_connections:
                    merged_connections.append(conn_base)
            if inst != base:
                del graphdict[inst]
        merged_connections = [c for c in merged_connections if c != base]
        graphdict[base] = merged_connections

    # Update all connection lists to use base names
    for key in list(graphdict.keys()):
        graphdict[key] = list(
            dict.fromkeys(_base_name(conn) for conn in graphdict[key])
        )
        graphdict[key] = [c for c in graphdict[key] if c != key]

    # Connect compute resources to gateway resources in the final simplified graph.
    # When networking groups (VPC/subnets) are removed, the implied relationship
    # between compute (e.g. Fargate in private subnet) and gateways (e.g. NAT in
    # public subnet) is lost. Restore it by directly connecting compute -> gateway.
    if gateway_types and compute_types:
        all_gateways = [k for k in graphdict if _is_gateway(k)]
        if all_gateways:
            for node in graphdict:
                if _is_compute(node):
                    for gw in all_gateways:
                        if gw not in graphdict[node]:
                            graphdict[node].append(gw)

    # Clean up shared_services group: connection bridging may have replaced removed
    # children (e.g. EIP) with their successors (e.g. IGW, NAT gateway). Remove
    # any children that were themselves removed or that aren't shared service types.
    provider = get_primary_provider_or_default(tfdata)
    shared_group = f"{provider}_group.shared_services"
    if shared_group in graphdict:
        shared_types = set(constants.get("SHARED_SERVICES", []))

        def _is_shared_service(name: str) -> bool:
            base = helpers.get_no_module_name(name)
            if not base:
                return False
            return base.split(".")[0] in shared_types

        graphdict[shared_group] = [
            child
            for child in graphdict[shared_group]
            if not _should_remove(child) and _is_shared_service(child)
        ]
        _collapse_box_by_type(tfdata, shared_group)

    _add_summaries(tfdata, summaries)
    for source, target in summary_links:
        source, target = _base_resource(source), _base_resource(target)
        if source in graphdict and target in graphdict:
            if target not in graphdict[source]:
                graphdict[source].append(target)


def _internet_gateway_links(
    graphdict: Dict[str, List[str]],
    igw_types: set,
    nat_types: set,
    is_group,
    is_compute,
) -> List[Tuple[str, str]]:
    """Compute -> internet gateway lines for networks drawn without boxes.

    In the full diagram, compute in a VPC with an internet gateway is drawn
    in the same box as the gateway, which shows how it reaches the internet.
    Simplified mode removes the box, which left the gateway linked to
    nothing but the internet. Only for networks without a NAT gateway: those
    reach the internet through the NAT, linked by SIMPLIFIED_GATEWAY_TYPES.
    """

    def kind(node: str) -> str:
        return helpers.get_no_module_name(node).split(".")[0]

    links: List[Tuple[str, str]] = []
    for network, children in graphdict.items():
        gateways = [c for c in children if kind(c) in igw_types]
        if not gateways:
            continue
        inside, queue = set(), list(children)
        while queue:
            node = queue.pop()
            if node in inside:
                continue
            inside.add(node)
            if is_group(node):
                queue.extend(graphdict.get(node, []))
        if any(kind(n) in nat_types for n in inside):
            continue
        for node in sorted(inside):
            if is_compute(node) and not is_group(node):
                links.extend((node, gateway) for gateway in gateways)
    return links


def _summary_node(summary: Dict[str, Any]) -> str:
    """The pseudo-node a simplified-mode summary is drawn as."""
    return summary.get("node") or f"{summary['types'][0]}.summary"


def _summary_links(
    graphdict: Dict[str, List[str]],
    summaries: List[Tuple[Dict[str, Any], int]],
    removed: set,
    is_group,
) -> List[Tuple[str, str]]:
    """Lines to keep when simplified mode draws a type as one counted icon.

    Summaries linked to each other are joined in the order they are listed
    (IAM roles -> IAM policies), and a summary marked ``link_users`` points
    at every kept resource linked to one of its members (the resources that
    assume the roles). Without them the counted icons float unconnected.
    """
    owner = {}
    for summary, _ in summaries:
        types = set(summary.get("types", []))
        for node in graphdict:
            if helpers.get_no_module_name(node).split(".")[0] in types:
                owner[node] = summary
    links: List[Tuple[str, str]] = []

    def add(link: Tuple[str, str]) -> None:
        if link[0] != link[1] and link not in links:
            links.append(link)

    order = [id(summary) for summary, _ in summaries]
    for source, targets in graphdict.items():
        for target in targets:
            for a, b in ((source, target), (target, source)):
                if a not in owner:
                    continue
                if b in owner:
                    first, second = sorted(
                        (owner[a], owner[b]), key=lambda s: order.index(id(s))
                    )
                    add((_summary_node(first), _summary_node(second)))
                elif (
                    owner[a].get("link_users") and b not in removed and not is_group(b)
                ):
                    add((_summary_node(owner[a]), b))
    return links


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


def _collapse_box_by_type(tfdata: Dict[str, Any], box: str) -> None:
    """Draw several members of one type in a box as one icon with a count."""
    graphdict = tfdata["graphdict"]
    by_type: Dict[str, List[str]] = {}
    for member in graphdict.get(box, []):
        by_type.setdefault(helpers.get_no_module_name(member).split(".")[0], []).append(
            member
        )
    for resource_type, members in by_type.items():
        distinct = {_base_resource(m) for m in members}
        if len(distinct) < 2:
            continue
        node = f"{resource_type}.summary"
        label = helpers._service_type_label(f"{resource_type}.x")
        _set_label(tfdata, node, f"{label} ×{len(distinct)}")
        graphdict[node] = []
        for member in members:
            graphdict[node].extend(
                t for t in graphdict.pop(member, []) if t not in graphdict[node]
            )
        for source, links in graphdict.items():
            if any(m in links for m in members):
                kept = [t for t in links if t not in members]
                if node not in kept and source != node:
                    kept.append(node)
                graphdict[source] = kept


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
    group_types = set(_load_config_constants(tfdata).get("GROUP_NODES", []))

    def is_group(node: str) -> bool:
        return helpers.get_no_module_name(node).split(".")[0] in group_types

    parents: Dict[str, List[str]] = {}
    for src, targets in graph.items():
        if is_group(src):
            for target in targets:
                parents.setdefault(target, []).append(src)

    def boxes_around(box: str) -> Set[str]:
        seen: Set[str] = set()
        pending = list(parents.get(box, []))
        while pending:
            outer = pending.pop()
            if outer not in seen:
                seen.add(outer)
                pending.extend(parents.get(outer, []))
        return seen

    for node, boxes in parents.items():
        if len(boxes) < 2:
            continue
        outer = [b for b in boxes if any(b in boxes_around(o) for o in boxes)]
        if len(outer) < len(boxes):
            for box in outer:
                graph[box] = [link for link in graph[box] if link != node]
    # Invented types under their public tv_ names (issue #255)
    return helpers.rename_nodes(graph, helpers.public_name)
