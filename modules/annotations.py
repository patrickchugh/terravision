"""Annotations module for TerraVision.

This module handles automatic and user-defined annotations for Terraform architecture diagrams.
It processes annotation rules to add, remove, connect, and modify nodes in the graph.
"""

import copy
import functools
from typing import Any, Callable, Dict, Iterator, List, NoReturn, Optional, Tuple
import click
import modules.config_loader as config_loader
import modules.helpers as helpers

# Annotation schema versions accepted by the merger.
# 0.1 is the legacy single-file format. 0.2 adds the `flows` section
# and the two-file (terravision.yml + terravision.ai.yml) model.
# 0.3 adds top-level `fontsize` and `iconsize` keys.
SUPPORTED_ANNOTATION_FORMATS = {"0.1", "0.2", "0.3"}


def _validate_format(annotations: Optional[Dict[str, Any]], source_label: str) -> None:
    """Reject annotation files declaring an unsupported `format` value.

    Files without a `format` field are accepted (legacy 0.1 behaviour).
    """
    if not annotations:
        return
    fmt = annotations.get("format")
    if fmt is None:
        return
    if str(fmt) not in SUPPORTED_ANNOTATION_FORMATS:
        click.echo(
            click.style(
                f"  WARNING: {source_label} declares unsupported format "
                f"'{fmt}'. Accepted: {sorted(SUPPORTED_ANNOTATION_FORMATS)}. "
                f"Annotations from this file will be ignored.",
                fg="yellow",
            )
        )


def _merge_add(sources: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """``add`` keyed by node name; per attribute, later sources win.

    Tolerates the list-of-strings shape documented in data-model.md.
    """
    added: Dict[str, Dict[str, Any]] = {}
    for src in sources:
        src_add = src.get("add")
        if isinstance(src_add, list):
            for node in src_add:
                if isinstance(node, str):
                    added.setdefault(node, {})
        elif isinstance(src_add, dict):
            _merge_attributes(added, src_add)
    return added


def _merge_attributes(
    merged: Dict[str, Dict[str, Any]], section: Dict[str, Any]
) -> None:
    """Lay one source's attributes for each node over those already merged."""
    for node, attrs in section.items():
        merged.setdefault(node, {})
        if isinstance(attrs, dict):
            merged[node].update(attrs)


def _target_index(existing: List[Any], target_name: Any) -> Optional[int]:
    """Where *target_name* is in a connect list of names and {name: label}."""
    for i, entry in enumerate(existing):
        name = next(iter(entry)) if isinstance(entry, dict) else entry
        if name == target_name:
            return i
    return None


def _merge_connect_target(existing: List[Any], target: Any) -> None:
    """Add a connect target to *existing*, or relabel the entry already there."""
    if isinstance(target, dict):
        target_name = next(iter(target))
        target_label = target[target_name]
    else:
        target_name = target
        target_label = None

    index = _target_index(existing, target_name)
    entry = {target_name: target_label} if target_label is not None else target_name
    if index is None:
        existing.append(entry)
    elif target_label is not None:
        existing[index] = entry
    # If higher source has bare string and lower had a label, the
    # lower-source label is preserved (user labels never disappear
    # silently).


def _merge_connect(sources: List[Dict[str, Any]]) -> Dict[str, List[Any]]:
    """``connect`` by source node, each with its list of targets.

    Targets may be bare strings or {target: label} dicts. Same target from a
    higher-precedence source replaces the lower-precedence entry (so user
    labels win).
    """
    connected: Dict[str, List[Any]] = {}
    for src in sources:
        for source_node, targets in (src.get("connect") or {}).items():
            existing = connected.setdefault(source_node, [])
            for target in targets or []:
                _merge_connect_target(existing, target)
    return connected


def _merge_disconnect(sources: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """``disconnect`` by source node, as a union of each one's targets."""
    disconnected: Dict[str, List[str]] = {}
    for src in sources:
        for source_node, targets in (src.get("disconnect") or {}).items():
            _add_missing(disconnected.setdefault(source_node, []), targets)
    return disconnected


def _add_missing(existing: List[str], items: Optional[List[str]]) -> None:
    """Append the *items* that *existing* does not have yet."""
    for item in items or []:
        if item not in existing:
            existing.append(item)


def _merge_remove(sources: List[Dict[str, Any]]) -> List[str]:
    """``remove`` as a union of every source's list."""
    removed: List[str] = []
    for src in sources:
        _add_missing(removed, src.get("remove"))
    return removed


def _merge_update(sources: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """``update`` by resource; per attribute, later sources win."""
    updated: Dict[str, Dict[str, Any]] = {}
    for src in sources:
        _merge_attributes(updated, src.get("update") or {})
    return updated


def _merge_flows(sources: List[Dict[str, Any]]) -> Dict[str, Any]:
    """``flows`` by flow name.

    A higher precedence flow REPLACES the lower-precedence flow with the same
    name (no per-step merging).
    """
    flows: Dict[str, Any] = {}
    for src in sources:
        flows.update((src.get("flows") or {}).items())
    return flows


# How each section of an annotation file is merged, in the order the merged
# dict lists them. disconnect and remove are applied after connect and add at
# render time, so they always win.
_SECTION_MERGERS = (
    ("add", _merge_add),
    ("connect", _merge_connect),
    ("disconnect", _merge_disconnect),
    ("remove", _merge_remove),
    ("update", _merge_update),
    ("flows", _merge_flows),
)


def merge_annotations(
    ai_annotations: Optional[Dict[str, Any]] = None,
    user_annotations: Optional[Dict[str, Any]] = None,
    cli_annotations: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Merge AI / user / CLI annotation sources into a single dict.

    Precedence (lowest to highest): AI file -> user file -> --annotate
    CLI file. Later sources override earlier ones, with these rules:

      * ``title``: scalar; highest-precedence source wins.
      * ``add``: dict keyed by node name; per-attribute later wins.
        List-of-strings shape is also tolerated.
      * ``connect``: dict by source node; target lists are unioned;
        when the same source+target appears in two files, the higher
        precedence label wins (a bare-string entry in a higher source
        does NOT erase a label set by a lower source — user labels
        never disappear silently).
      * ``disconnect`` / ``remove``: list union. The renderer applies
        these AFTER add/connect, so a removal always beats an addition
        for the same node.
      * ``update``: dict by resource; per-attribute later wins.
      * ``flows``: dict by flow name. If both files define a flow with
        the same name, the higher-precedence flow REPLACES the entire
        lower-precedence flow — there is no per-step merging because
        that would be too confusing to debug.

    The AI file is never trusted to overwrite a user-authored value:
    any conflict resolves to the user (or CLI) value. The merged dict
    has the same shape as a single annotation file and can be passed
    straight to ``add_annotations()`` / ``modify_nodes()`` /
    ``modify_metadata()``.

    Args:
        ai_annotations: Parsed terravision.ai.yml content (lowest precedence).
        user_annotations: Parsed terravision.yml content.
        cli_annotations: Parsed --annotate file content (highest precedence).

    Returns:
        Merged annotation dict. Empty dict when all sources are None/empty.
    """
    # A graph written by TerraVision names invented types with tv_; the
    # pipeline uses the short names (issue #255)
    ai_annotations, user_annotations, cli_annotations = (
        helpers.rename_nodes(a, helpers.internal_name) if a else a
        for a in (ai_annotations, user_annotations, cli_annotations)
    )
    _validate_format(ai_annotations, "terravision.ai.yml")
    _validate_format(user_annotations, "terravision.yml")
    _validate_format(cli_annotations, "--annotate file")

    sources: List[Dict[str, Any]] = [
        s for s in (ai_annotations, user_annotations, cli_annotations) if s
    ]
    if not sources:
        return {}

    merged: Dict[str, Any] = {}

    # `format`: highest precedence wins (informational only).
    for src in sources:
        if src.get("format") is not None:
            merged["format"] = src["format"]

    # `title`: scalar, highest precedence wins.
    for src in sources:
        if src.get("title"):
            merged["title"] = src["title"]

    for section, merge_section in _SECTION_MERGERS:
        merged_section = merge_section(sources)
        if merged_section:
            merged[section] = merged_section

    # `generated_by` is informational metadata that lives only in the AI
    # file. We surface it on the merged dict for downstream logging but
    # add_annotations() must NOT apply it to the graph.
    if ai_annotations and ai_annotations.get("generated_by"):
        merged["generated_by"] = ai_annotations["generated_by"]

    return merged


def _get_provider_auto_annotations(tfdata: Dict[str, Any]) -> List[Dict]:
    """
    Get provider-specific AUTO_ANNOTATIONS from the appropriate cloud config.

    Extracts provider from tfdata, loads the correct config, and returns
    the provider-specific AUTO_ANNOTATIONS constant.

    Args:
        tfdata: Dictionary containing provider_detection with primary_provider

    Returns:
        List of auto-annotation rules for the detected provider

    Raises:
        ValueError: If provider detection not found in tfdata
        config_loader.ConfigurationError: If provider config cannot be loaded

    Note:
        This function NO LONGER falls back to AWS. Provider detection must
        be run before calling this function.
    """
    # Extract provider from tfdata (set by provider_detector)
    if not tfdata.get("provider_detection"):
        raise ValueError(
            "provider_detection not found in tfdata. "
            "Ensure detect_providers(tfdata) is called before add_annotations()."
        )

    provider = tfdata["provider_detection"]["primary_provider"]

    # Load provider-specific config
    config = config_loader.load_config(provider)

    # Get the provider-specific AUTO_ANNOTATIONS constant
    # Convention: {PROVIDER}_AUTO_ANNOTATIONS (e.g., AWS_AUTO_ANNOTATIONS)
    provider_upper = provider.upper()
    annotations_attr = f"{provider_upper}_AUTO_ANNOTATIONS"

    if hasattr(config, annotations_attr):
        return getattr(config, annotations_attr)
    else:
        raise config_loader.ConfigurationError(
            f"Provider config for '{provider}' does not define {annotations_attr}. "
            f"Please add {annotations_attr} to cloud_config_{provider}.py"
        )


def _auto_linked_node(graphdict: Dict[str, List[str]], new_node: str) -> str:
    """The graph node an auto-annotation's ``link`` entry stands for.

    A wildcard (e.g., "aws_service.*") is a node the graph has of that type,
    or ".this" when it has none. Any other name is used as it is, and added
    to the graph when it is not there.
    """
    if new_node.endswith(".*"):
        node_type = new_node.split(".")[0]
        return (
            helpers.find_resource_containing(graphdict.keys(), node_type)
            or node_type + ".this"
        )
    if new_node not in graphdict:
        graphdict[new_node] = list()
    return new_node


def _link_to_annotation(
    graphdict: Dict[str, List[str]],
    node: str,
    annotation_node: str,
    delete_nodes: Optional[List[str]],
) -> None:
    """Point *node* at *annotation_node*, dropping its links to *delete_nodes*."""
    graphdict[node] = helpers.append_dictlist(graphdict[node], annotation_node)
    for delnode in delete_nodes or []:
        conns_to_remove = [
            conn
            for conn in graphdict.get(node, [])
            if helpers.get_no_module_name(conn).startswith(delnode)
        ]
        for conn in conns_to_remove:
            graphdict[node].remove(conn)
    # Ensure annotation node exists in graph
    if not graphdict.get(annotation_node):
        graphdict[annotation_node] = list()


def _apply_auto_annotation(
    tfdata: Dict[str, Any], node: str, rule: Dict[str, Any]
) -> None:
    """Link *node* to each node its auto-annotation *rule* names."""
    graphdict = tfdata["graphdict"]
    for new_node in rule["link"]:
        annotation_node = _auto_linked_node(graphdict, new_node)
        if rule["arrow"] == "forward":
            _link_to_annotation(graphdict, node, annotation_node, rule.get("delete"))
        else:
            # Reverse arrow: annotation node -> current node
            graphdict[annotation_node] = [
                *(graphdict.get(annotation_node) or []),
                node,
            ]
        # Initialize metadata for annotation node only if it doesn't exist
        if annotation_node not in tfdata["meta_data"]:
            tfdata["meta_data"][annotation_node] = dict()


def _matching_rules(
    tfdata: Dict[str, Any], auto_annotations: List[Dict[str, Any]]
) -> List[Tuple[str, Dict[str, Any]]]:
    """Each node in the graph with each auto-annotation rule for its type."""
    return [
        (node, rule)
        for node in tfdata["graphdict"]
        for auto_node in auto_annotations
        for prefix, rule in auto_node.items()
        if helpers.get_no_module_name(node).startswith(prefix)
        and _attributes_allow(tfdata, node, rule)
    ]


def _attribute(metadata: Any, path: str) -> Any:
    """An attribute by its dotted path; a nested block is read at its first."""
    for name in path.split("."):
        if isinstance(metadata, list):
            metadata = metadata[0] if metadata else None
        if not isinstance(metadata, dict):
            return None
        metadata = metadata.get(name)
    return metadata


def _attributes_allow(tfdata: Dict[str, Any], node: str, rule: Dict[str, Any]) -> bool:
    """Whether the plan's values for a node pass a rule's conditions."""
    if not (rule.get("only_if") or rule.get("unless")):
        return True
    plan = tfdata.get("original_metadata") or {}
    metadata = plan.get(node) or plan.get(helpers.remove_numbered_suffix(node)) or {}
    return all(
        _attribute(metadata, path) in values
        for path, values in rule.get("only_if", {}).items()
    ) and not any(
        _attribute(metadata, path) in values
        for path, values in rule.get("unless", {}).items()
    )


def _is_called(node: str, tfdata: Dict[str, Any], hosts: List[str]) -> bool:
    """Whether an icon points at the node, other than what it runs in."""
    return any(
        node in targets
        and source != node
        and not helpers.is_group(source)
        and not helpers.get_no_module_name(source).startswith(tuple(hosts))
        for source, targets in tfdata["graphdict"].items()
    )


def add_entry_points(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Draw who opens what nothing else in the diagram calls.

    Applies the auto annotations marked ``unless_called``, such as users to a
    web app. A load balancer or another app that calls it is the way in
    instead, which shows only once every arrow has its direction, so this
    runs after reverse_relations. A node that terravision.yml removes is not
    drawn.
    """
    provider = tfdata["provider_detection"]["primary_provider"]
    config = config_loader.load_config(provider)
    hosts = getattr(config, f"{provider.upper()}_NOT_CALLERS", [])
    removed = (tfdata.get("annotations") or {}).get("remove") or []
    rules = _matching_rules(tfdata, _get_provider_auto_annotations(tfdata))
    for node, rule in rules:
        if (
            rule.get("unless_called")
            and not set(rule["link"]) & set(removed)
            and not _is_called(node, tfdata, hosts)
        ):
            _apply_auto_annotation(tfdata, node, rule)
    return tfdata


def use_internal_names(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Accept the tv_ names of invented types in annotations of Terraform code.

    TerraVision writes tv_aws_group where the pipeline uses aws_group; an
    annotation file may use either.
    """
    if tfdata.get("annotations"):
        tfdata["annotations"] = helpers.rename_nodes(
            tfdata["annotations"], helpers.internal_name
        )
    return tfdata


def add_annotations(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Apply automatic and user-defined annotations to the Terraform graph.

    Processes both automatic cloud provider annotations and custom user annotations
    to modify the graph structure, add connections, and update metadata.

    This function is provider-aware and will use the correct AUTO_ANNOTATIONS
    based on the cloud provider detected in tfdata["provider_detection"].

    Args:
        tfdata: Dictionary containing graph data with keys:
            - graphdict: Node connections dictionary
            - meta_data: Resource metadata dictionary
            - annotations: Optional user-defined annotations
            - provider_detection: Provider detection result (optional)

    Returns:
        Modified tfdata dictionary with updated graphdict and meta_data
    """
    # Get provider-specific auto annotations
    auto_annotations = _get_provider_auto_annotations(tfdata)

    # Apply automatic cloud provider annotations
    for node, rule in _matching_rules(tfdata, auto_annotations):
        if not rule.get("unless_called"):
            _apply_auto_annotation(tfdata, node, rule)

    # Apply user-defined annotations from terravision.yml if present.
    # AI-generated annotations are handled SEPARATELY by
    # apply_ai_annotations() in a later pipeline step — the AI must
    # see the fully enriched graphdict (after handle_special_resources,
    # create_multiple_resources, match_resources, etc.) to label
    # nodes by their final renderer-visible names.
    if tfdata.get("annotations"):
        tfdata["annotations"] = resolve_annotation_names(tfdata["annotations"], tfdata)
        tfdata["graphdict"] = modify_nodes(tfdata["graphdict"], tfdata["annotations"])
        tfdata["meta_data"] = modify_metadata(
            tfdata["annotations"], tfdata["graphdict"], tfdata["meta_data"]
        )

    return tfdata


def _numbered_siblings(graphdict: Dict[str, List[str]]) -> List[List[str]]:
    """Groups of numbered nodes that are instances of the same resource.

    We use remove_numbered_suffix (strips both [N] and ~M) so that
    aws_efs_mount_target.this[0]~1 and aws_efs_mount_target.this[1]~2 land in
    the same sibling group.
    """
    base_to_siblings: Dict[str, List[str]] = {}
    for key in graphdict:
        if "~" in key or "[" in key:
            base = helpers.remove_numbered_suffix(key)
            base_to_siblings.setdefault(base, []).append(key)
    return [siblings for siblings in base_to_siblings.values() if len(siblings) > 1]


def _labels_for_sibling(source_labels: List[Any], sib_targets: List[str]) -> List[Any]:
    """*source_labels* with each target renamed to the sibling's own copy of it."""
    # Base target name -> actual target name for this sibling's connections,
    # so we can remap labels whose targets are also numbered instances.
    base_to_actual = {helpers.remove_numbered_suffix(tgt): tgt for tgt in sib_targets}
    remapped: List[Any] = []
    for label_entry in source_labels:
        if isinstance(label_entry, dict):
            orig_target = next(iter(label_entry))
            orig_base = helpers.remove_numbered_suffix(orig_target)
            actual = base_to_actual.get(orig_base, orig_target)
            remapped.append({actual: label_entry[orig_target]})
        else:
            remapped.append(label_entry)
    return remapped


def _first_edge_labels(
    siblings: List[str], meta: Dict[str, Dict[str, Any]]
) -> Optional[List[Any]]:
    """The edge_labels of the first sibling that has any."""
    for sib in siblings:
        labels = (meta.get(sib) or {}).get("edge_labels")
        if labels:
            return labels
    return None


def _fan_out_edge_labels_to_numbered_siblings(
    tfdata: Dict[str, Any],
) -> None:
    """Copy edge_labels from a numbered resource to its siblings.

    The AI typically labels ``aws_fargate.ecs~1 -> target`` but not the
    identical edges from ``~2`` and ``~3``. This helper detects the
    ``~N`` suffix, finds all siblings with the same base name, and
    copies the ``edge_labels`` to each sibling — remapping target names
    so they match the sibling's actual connections in graphdict.

    For example, if ``~1`` has a label for target
    ``aws_efs_mount_target.this[0]~1`` and ``~2`` connects to
    ``aws_efs_mount_target.this[1]~2``, the label is remapped to the
    ``~2`` target name so ``get_edge_labels`` can find it at render
    time.
    """
    graphdict = tfdata["graphdict"]
    meta = tfdata["meta_data"]

    for siblings in _numbered_siblings(graphdict):
        source_labels = _first_edge_labels(siblings, meta)
        if not source_labels:
            continue
        # Fan out to every sibling that doesn't already have labels.
        for sib in siblings:
            sib_meta = meta.get(sib)
            if sib_meta is None or sib_meta.get("edge_labels"):
                continue
            sib_meta["edge_labels"] = _labels_for_sibling(
                source_labels, graphdict.get(sib, [])
            )


def apply_ai_annotations(
    tfdata: Dict[str, Any], ai_annotations: Dict[str, Any]
) -> Dict[str, Any]:
    """Apply AI-generated annotations to fully-enriched tfdata.

    Called from compile_tfdata AFTER _enrich_graph_data has finished,
    so the AI's references resolve against the final graphdict the
    renderer iterates. The AI annotations are merged with any
    user-authored annotations already present in tfdata['annotations']
    using the standard precedence rules (user wins on conflict).

    The deterministic graph (the topology) is left intact — only edge
    labels, the title, and external-actor connections are added on top.
    """
    if not ai_annotations:
        return tfdata

    user_ann = tfdata.get("annotations") or None
    merged = merge_annotations(
        ai_annotations=ai_annotations,
        user_annotations=user_ann,
        cli_annotations=None,
    )
    if not merged:
        return tfdata

    if merged.get("generated_by"):
        gb = merged["generated_by"]
        click.echo(
            click.style(
                f"\n  AI annotations from {gb.get('backend', '?')}/"
                f"{gb.get('model', '?')} ({gb.get('timestamp', '?')})\n",
                fg="cyan",
            )
        )

    tfdata["graphdict"] = modify_nodes(tfdata["graphdict"], merged)
    tfdata["meta_data"] = modify_metadata(
        merged, tfdata["graphdict"], tfdata["meta_data"]
    )
    # Fan out edge labels from ~1 instances to ~2, ~3, etc. so all
    # numbered instances of the same resource show the same labels.
    _fan_out_edge_labels_to_numbered_siblings(tfdata)
    # Remember the merged dict for downstream consumers (the renderer
    # reads tfdata['annotations'] when fetching titles, etc.).
    tfdata["annotations"] = merged
    return tfdata


def _nodes_matching(graphdict: Dict[str, List[str]], pattern: str) -> List[str]:
    """Nodes whose name, without its module, starts with the text before ``*``."""
    prefix = pattern.split("*")[0]
    return [
        node
        for node in graphdict
        if helpers.get_no_module_name(node).startswith(prefix)
    ]


def _connect_nodes(
    graphdict: Dict[str, List[str]], startnode: str, target: Any
) -> None:
    """Link *startnode*, or every node it matches as a wildcard, to *target*.

    A target is a node name, or ``{name: label}`` for a labelled arrow.
    """
    connection = list(target)[0] if isinstance(target, dict) else target
    click.echo(f"{startnode} --> {connection}")
    if "*" in startnode:
        sources = _nodes_matching(graphdict, startnode)
    elif startnode in graphdict:
        sources = [startnode]
    else:
        # Defensive: a connect entry whose source node does not exist in
        # graphdict cannot be processed. This would normally be caught by
        # the annotation file validator, but if a malformed file ever
        # reaches here we drop the entry with a warning rather than
        # crashing the whole render with a KeyError.
        click.echo(
            click.style(
                f"  WARNING: connect source '{startnode}' not in "
                f"graphdict; skipping",
                fg="yellow",
            )
        )
        return
    for node in sources:
        if connection not in graphdict[node]:
            graphdict[node].append(connection)


def _disconnect_nodes(
    graphdict: Dict[str, List[str]], startnode: str, connection: str
) -> None:
    """Unlink *startnode*, or every node it matches as a wildcard."""
    click.echo(f"{startnode} -/-> {connection}")
    if "*" in startnode:
        sources = _nodes_matching(graphdict, startnode)
    else:
        sources = [startnode]
    for node in sources:
        if connection in graphdict.get(node, []):
            graphdict[node].remove(connection)


def _remove_nodes(graphdict: Dict[str, List[str]], node: str) -> None:
    """Delete *node*, or every node it matches as a wildcard, from the graph."""
    if node not in graphdict and "*" not in node:
        return
    click.echo(f"~ {node}")
    for name in _nodes_matching(graphdict, node) if "*" in node else [node]:
        graphdict.pop(name, None)


def modify_nodes(
    graphdict: Dict[str, List[str]], annotate: Dict[str, Any]
) -> Dict[str, List[str]]:
    """Modify graph nodes based on user-defined annotations.

    Processes user annotations to add nodes, create connections, remove connections,
    and delete nodes from the graph. Supports wildcard patterns for bulk operations.

    Args:
        graphdict: Dictionary mapping node names to lists of connected nodes
        annotate: User annotation dictionary with optional keys:
            - add: Nodes to add
            - connect: Connections to create
            - disconnect: Connections to remove
            - remove: Nodes to delete

    Returns:
        Modified graphdict with user annotations applied
    """
    click.echo("\nApplying Annotations:\n")

    if annotate.get("title"):
        click.echo(f"Title: {annotate['title']}\n")

    # Add new nodes to the graph. Use setdefault so we don't clobber
    # edges that an earlier pipeline step (e.g. auto-annotations)
    # already attached to this node.
    for node in annotate.get("add") or []:
        click.echo(f"+ {node}")
        graphdict.setdefault(node, [])

    # Create new connections between nodes
    for startnode in annotate.get("connect") or []:
        for target in annotate["connect"][startnode]:
            _connect_nodes(graphdict, startnode, target)

    # Remove existing connections between nodes
    for startnode in annotate.get("disconnect") or []:
        for connection in annotate["disconnect"][startnode]:
            _disconnect_nodes(graphdict, startnode, connection)

    # Delete nodes from the graph
    for node in annotate.get("remove") or []:
        _remove_nodes(graphdict, node)

    return graphdict


def _add_node_metadata(
    added: Dict[str, Any], metadata: Dict[str, Dict[str, Any]]
) -> None:
    """Give each newly added node a metadata entry holding its attributes."""
    for node in added:
        if node not in metadata:
            metadata[node] = {}
        # Copy all attributes from annotation to metadata. The shape of an
        # `add` entry can be a dict (preferred) or — when the caller passes
        # a list-of-strings — None; treat None as no attributes to apply.
        attrs = added[node]
        if isinstance(attrs, dict):
            for param, value in attrs.items():
                metadata[node][param] = value


def _add_edge_labels(
    connect: Dict[str, Any],
    graphdict: Dict[str, List[str]],
    metadata: Dict[str, Dict[str, Any]],
) -> None:
    """Record each ``connect`` entry's targets and labels on its source node.

    A node named in full keeps its own labels ahead of those of a wildcard.
    """
    for node in sorted(connect, key=lambda name: "*" in name):
        if "*" in node:
            for key in _nodes_matching(graphdict, node):
                own = metadata.setdefault(key, {}).get("edge_labels") or []
                metadata[key]["edge_labels"] = [*own, *(connect[node] or [])]
        else:
            # Defensively initialise metadata for the source node if it does
            # not yet exist (can happen when modify_nodes has just appended
            # a brand-new connect source that did not have a metadata entry,
            # e.g. an AI-suggested external actor that did not get an
            # explicit `add`).
            if node not in metadata:
                metadata[node] = {}
            metadata[node]["edge_labels"] = connect[node]


def _update_targets(
    name: str, graphdict: Dict[str, List[str]], metadata: Dict[str, Dict[str, Any]]
) -> List[str]:
    """Nodes an ``update`` entry applies to; empty when its name matches none."""
    if "*" in name:
        return helpers.list_of_dictkeys_containing(metadata, name.split("*")[0])
    return [name] if name in metadata or name in graphdict else []


def _update_node_metadata(
    update: Dict[str, Any],
    graphdict: Dict[str, List[str]],
    metadata: Dict[str, Dict[str, Any]],
) -> None:
    """Set attributes on existing nodes.

    A name that matches no node is skipped with a warning rather than failing
    the whole run.
    """
    for node, attrs in update.items():
        targets = _update_targets(node, graphdict, metadata)
        if not targets:
            warning = _update_not_applied(node, set(metadata) | set(graphdict))
            click.echo(click.style(f"  WARNING: {warning}", fg="yellow"))
            continue
        for key in targets:
            for param, value in (attrs if isinstance(attrs, dict) else {}).items():
                metadata.setdefault(key, {})[param] = value


def modify_metadata(
    annotations: Dict[str, Any],
    graphdict: Dict[str, List[str]],
    metadata: Dict[str, Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Modify resource metadata based on user-defined annotations.

    Updates metadata for nodes including edge labels, custom attributes, and
    resource properties. Supports wildcard patterns for bulk updates.

    Args:
        annotations: User annotation dictionary with optional keys:
            - connect: Edge labels for connections
            - add: New nodes with attributes
            - update: Attribute updates for existing nodes
        graphdict: Dictionary mapping node names to connected nodes
        metadata: Dictionary mapping node names to their metadata attributes

    Returns:
        Modified metadata dictionary with user annotations applied
    """
    # IMPORTANT ORDERING NOTE:
    # `add` MUST be processed before `connect` because `add` initialises
    # metadata[node] = {} which would otherwise wipe any edge_labels that
    # `connect` had just written for the same node. Previously the order
    # was reversed and edge labels for nodes that appeared in both
    # sections (e.g. an external actor in `add` that also has labelled
    # outbound connections in `connect`) were silently destroyed.

    if annotations.get("add"):
        _add_node_metadata(annotations["add"], metadata)
    if annotations.get("connect"):
        _add_edge_labels(annotations["connect"], graphdict, metadata)
    if annotations.get("update"):
        _update_node_metadata(annotations["update"], graphdict, metadata)

    return metadata


def _resolve_links(
    section: Dict[str, Any], drawn: Callable[[Any], Any]
) -> Dict[str, List[Any]]:
    """A connect or disconnect section with every name put through *drawn*."""
    resolved = {}
    for src, targets in section.items():
        items = []
        for target in targets if isinstance(targets, list) else []:
            if isinstance(target, dict):
                items.append({drawn(k): v for k, v in target.items()})
            else:
                items.append(drawn(target))
        resolved[drawn(src)] = items
    return resolved


def _resolve_step(step: Any, drawn_copy: Callable[[Any], Any]) -> None:
    """Put the node, or both ends of the arrow, a flow step names through
    *drawn_copy*."""
    resource = step.get("resource") if isinstance(step, dict) else None
    if not isinstance(resource, str):
        return
    if "->" in resource:
        src, _, tgt = resource.partition("->")
        step["resource"] = f"{drawn_copy(src.strip())} -> {drawn_copy(tgt.strip())}"
    else:
        step["resource"] = drawn_copy(resource)


def resolve_annotation_names(
    annotations: Dict[str, Any], tfdata: Dict[str, Any]
) -> Dict[str, Any]:
    """Annotations with each node name translated to the name now drawn.

    An annotation file names resources by their Terraform address, but the
    pipeline renames some: CONSOLIDATED_NODES merges several resources into
    one node (aws_lb.main becomes aws_lb.elb), handle_variants swaps the type
    for a variant (aws_lb.elb becomes aws_alb.elb), and count or for_each
    numbering leaves only copies (aws_alb.elb~1). A name the graph has is
    kept as it is; a renamed one is translated. Flow steps, which badge one
    exact node, take the first numbered copy of a resource drawn only as
    copies. Wildcards and new nodes under ``add`` are left alone.
    """
    out = copy.deepcopy(annotations)
    graph = tfdata.get("graphdict") or {}
    nodes = set(graph) | {t for targets in graph.values() for t in targets}

    def drawn(name: Any, exact: bool = False) -> Any:
        return (
            _drawn_name(name, nodes, tfdata, exact) if isinstance(name, str) else name
        )

    for key in ("connect", "disconnect"):
        if isinstance(out.get(key), dict):
            out[key] = _resolve_links(out[key], drawn)
    if isinstance(out.get("remove"), list):
        out["remove"] = [drawn(name) for name in out["remove"]]
    if isinstance(out.get("update"), dict):
        out["update"] = {drawn(name): attrs for name, attrs in out["update"].items()}
    drawn_copy = functools.partial(drawn, exact=True)
    for flow in (out.get("flows") or {}).values():
        for step in (flow or {}).get("steps") or []:
            _resolve_step(step, drawn_copy)
    return out


def _drawn_name(name: str, nodes: set, tfdata: Dict[str, Any], exact: bool) -> str:
    """The node *name* is drawn as now, or *name* itself when it is not renamed."""
    if "*" in name or name in nodes:
        return name
    base = name.split("~")[0]
    copies = sorted(n for n in nodes if n.split("~")[0] == base)
    if copies:
        return copies[0] if exact else name
    merged = tfdata.get("consolidated_into") or {}
    target = merged.get(name) or merged.get(base)
    if target and target != name:
        return _drawn_name(target, nodes, tfdata, exact)
    variant = _variant_drawn_for(name, nodes, tfdata)
    if not variant:
        return name
    return variant if exact else variant.split("~")[0]


def _variant_drawn_for(name: str, nodes: set, tfdata: Dict[str, Any]) -> Optional[str]:
    """The node drawn for *name* after its type was swapped for a variant."""
    base = name.split("~")[0]
    for node in sorted(nodes):
        sources = helpers._variant_sources(node, tfdata)
        if name in sources or base in {s.split("~")[0] for s in sources}:
            return node
    return None


def _update_not_applied(name: str, known_nodes=()) -> str:
    """Warning for an ``update`` entry that names no node in the graph.

    Suggests the closest real node name, preferring one of the same resource
    type, so the hint always names something the graph actually has.
    """
    if "*" in name:
        return helpers.public_text(
            f"The update for {name} is not applied: it matches no node in the "
            "graph. Check the pattern against the node names."
        )
    message = f"The update for {name} is not applied: {name} is not in the graph."
    suggestion = _closest_node(name, known_nodes)
    if suggestion:
        message += f" Did you mean {suggestion}?"
    return helpers.public_text(message)


def _closest_node(name: str, known_nodes) -> str:
    """The real node name nearest to *name*, or "" when the graph is empty."""
    import difflib

    nodes = sorted(n for n in known_nodes if isinstance(n, str))
    if not nodes:
        return ""
    same_type = [n for n in nodes if n.split(".")[0] == name.split(".")[0]]
    for pool in (same_type, nodes):
        match = difflib.get_close_matches(name, pool, n=1, cutoff=0.5)
        if match:
            return match[0]
    return same_type[0] if same_type else ""


# ---------------------------------------------------------------------------
# Flow badge computation (US5)
# ---------------------------------------------------------------------------

DEFAULT_FLOW_COLOR = "#E74C3C"


def compute_flow_step_numbers(
    flows: Dict[str, Any],
) -> tuple:
    """Compute continuous step numbers across all flows.

    Takes the ``flows`` dict from merged annotations and returns a
    triple of:

    * ``node_badges``  – ``{resource_name: [step_numbers]}``
    * ``edge_badges``  – ``{(src, tgt): [step_numbers]}``
    * ``legend_entries`` – ordered list of dicts with keys:
      ``step_number``, ``flow_name``, ``description``, ``xlabel``,
      ``detail``, ``color``

    Steps are numbered continuously across flows in iteration (merge)
    order.  A flow with zero steps is silently skipped.  When a
    resource string contains `` -> `` it is treated as an edge badge
    rather than a node badge.

    Args:
        flows: The ``flows`` section from the merged annotation dict.

    Returns:
        Tuple of (node_badges, edge_badges, legend_entries).
    """
    if not flows:
        return {}, {}, []

    node_badges: Dict[str, List[int]] = {}
    edge_badges: Dict[tuple, List[int]] = {}
    legend_entries: List[Dict[str, Any]] = []

    step_counter = 0

    for flow_name, flow_def in flows.items():
        if not flow_def:
            continue
        steps = flow_def.get("steps") or []
        if not steps:
            continue

        flow_color = flow_def.get("color", DEFAULT_FLOW_COLOR)
        flow_description = flow_def.get("description", "")

        for step in steps:
            step_counter += 1
            resource_ref = step.get("resource", "")
            detail = step.get("detail", "")
            xlabel = step.get("xlabel", "")

            # Edge badge: "src -> tgt"
            if " -> " in resource_ref:
                parts = resource_ref.split(" -> ", 1)
                src = parts[0].strip()
                tgt = parts[1].strip()
                edge_key = (src, tgt)
                edge_badges.setdefault(edge_key, []).append(step_counter)
            else:
                node_badges.setdefault(resource_ref, []).append(step_counter)

            legend_entries.append(
                {
                    "step_number": step_counter,
                    "flow_name": flow_name,
                    "description": flow_description,
                    "xlabel": xlabel,
                    "detail": detail,
                    "color": flow_color,
                }
            )

    return node_badges, edge_badges, legend_entries


# Keys a flow and each of its steps may have (see docs/annotations.md).
_FLOW_KEYS = {"description", "color", "steps"}
_STEP_KEYS = {"resource", "detail", "xlabel"}


def _reject_flows(problem: str) -> NoReturn:
    """Raise for a malformed ``flows`` section, showing the expected shape."""
    raise helpers.TerravisionError(
        f'Invalid flows: {problem}. Expected {{<flow name>: {{"description": '
        f'..., "steps": [{{"resource": "<node>" or "<node> -> <node>", '
        f'"detail": ...}}]}}}}.'
    )


def _check_step(step: Any, where: str, flow_name: Any) -> None:
    """Check the shape of one step; *where* is "step <number>"."""
    if not isinstance(step, dict):
        _reject_flows(f"{where} of flow {flow_name!r} must be an object")
    extra = sorted(set(step) - _STEP_KEYS)
    if extra:
        _reject_flows(f"{where} of flow {flow_name!r} has unknown keys {extra}")
    if not isinstance(step.get("resource"), str) or not step["resource"]:
        _reject_flows(f"{where} of flow {flow_name!r} needs a resource")
    for key in ("detail", "xlabel"):
        if key in step and not isinstance(step[key], str):
            _reject_flows(f"{key} of {where} in flow {flow_name!r} must be a string")


def _check_flow(name: Any, flow: Any) -> None:
    """Check the shape of one flow and its steps."""
    if not isinstance(flow, dict):
        _reject_flows(f"flow {name!r} must be an object")
    extra = sorted(set(flow) - _FLOW_KEYS)
    if extra:
        _reject_flows(f"flow {name!r} has unknown keys {extra}")
    for key in ("description", "color"):
        if key in flow and not isinstance(flow[key], str):
            _reject_flows(f"{key} of flow {name!r} must be a string")
    steps = flow.get("steps")
    if not isinstance(steps, list) or not steps:
        _reject_flows(f"flow {name!r} needs a non-empty list of steps")
    for i, step in enumerate(steps, 1):
        _check_step(step, f"step {i}", name)


def check_flows(flows: Any) -> Dict[str, Any]:
    """Check the shape of a ``flows`` section and return it.

    Flows arrive from agents as well as YAML files, so a malformed one gets
    a message naming the problem rather than a traceback while drawing.

    Raises:
        helpers.TerravisionError: When the shape is wrong.
    """
    if not isinstance(flows, dict) or not flows:
        _reject_flows("flows must be a non-empty object keyed by flow name")
    for name, flow in flows.items():
        _check_flow(name, flow)
    return flows


def _container_types() -> set:
    """Types drawn as boxes, which carry no step badge."""
    from modules.config import cloud_config_aws, cloud_config_azure, cloud_config_gcp

    return {
        *cloud_config_aws.AWS_GROUP_NODES,
        *cloud_config_azure.AZURE_GROUP_NODES,
        *cloud_config_gcp.GCP_GROUP_NODES,
    }


def _not_in_graph(address: str, nodes: set) -> str:
    """Why *address* names no node, suggesting a numbered copy if it has any."""
    copies = sorted(n for n in nodes if n.startswith(address + "~"))
    if copies:
        return f"{address} has numbered copies; name one, such as {copies[0]}"
    return f"{address} is not in the graph"


def _touches_container(src: str, dst: str, containers: set) -> bool:
    """Whether either end of an arrow is a type drawn as a box."""
    return bool({src.split(".", 1)[0], dst.split(".", 1)[0]} & containers)


def _undrawn_reason(
    ref: str, graph: Dict[str, List[str]], nodes: set, containers: set
) -> Optional[str]:
    """Why a flow step naming *ref* draws no badge, or None when it does."""
    if " -> " in ref:
        src, dst = (part.strip() for part in ref.split(" -> ", 1))
        for end in (src, dst):
            if end not in nodes:
                return f"{_not_in_graph(end, nodes)}."
        if dst not in graph.get(src, []) and src not in graph.get(dst, []):
            return f"there is no arrow between {src} and {dst}."
        if _touches_container(src, dst, containers):
            return "arrows to and from containers are not drawn."
        return None
    if ref not in nodes:
        return f"{_not_in_graph(ref, nodes)}."
    if ref.split(".", 1)[0] in containers:
        return f"{ref} is a container; name a node inside it."
    return None


def flow_warnings(flows: Dict[str, Any], graph: Dict[str, List[str]]) -> List[str]:
    """Steps whose badge will not be drawn on this graph.

    A step names a node, or an arrow as ``<node> -> <node>`` in either
    direction. Anything else draws no badge, silently, while the legend
    still lists the step.
    """
    nodes = set(graph) | {t for targets in graph.values() for t in targets}
    containers = _container_types()

    found = []
    number = 0
    for name, flow in flows.items():
        for step in flow.get("steps") or []:
            number += 1
            reason = _undrawn_reason(step["resource"], graph, nodes, containers)
            if reason:
                found.append(f"Step {number} of flow {name!r} draws no badge: {reason}")
    return [helpers.public_text(message) for message in found]


def edge_labels_to_connect(labels: Any) -> Dict[str, List[Dict[str, str]]]:
    """Turn ``{"<node> -> <node>": "label"}`` into the ``connect`` format.

    Raises:
        helpers.TerravisionError: When the shape is wrong.
    """
    if not isinstance(labels, dict) or not labels:
        raise helpers.TerravisionError(
            "Invalid edge_labels: expected a non-empty object such as "
            '{"aws_lambda_function.api -> aws_rds_postgres.db": "Reads records"}.'
        )
    connect: Dict[str, List[Dict[str, str]]] = {}
    for arrow, label in labels.items():
        if not isinstance(arrow, str) or " -> " not in arrow:
            raise helpers.TerravisionError(
                f"Invalid edge_labels key {arrow!r}: write the arrow as "
                '"<node> -> <node>".'
            )
        if not isinstance(label, str):
            raise helpers.TerravisionError(
                f"The label for {arrow!r} in edge_labels must be a string."
            )
        src, dst = (part.strip() for part in arrow.split(" -> ", 1))
        connect.setdefault(src, []).append({dst: label})
    return connect


def _arrow_as_drawn(
    graph: Dict[str, List[str]], src: str, dst: str
) -> Optional[Tuple[str, str]]:
    """The arrow between two nodes, in the direction the graph has it."""
    if dst in graph.get(src, []):
        return src, dst
    if src in graph.get(dst, []):
        return dst, src
    return None


def _label_arrow(
    tfdata: Dict[str, Any], src: str, dst: str, label: Any, containers: set
) -> Optional[str]:
    """Label the arrow between two nodes, or return why it is not drawn."""
    ends = f"{helpers.public_name(src)} -> {helpers.public_name(dst)}"
    where = f"The label {label!r} on {ends} is not drawn:"
    arrow = _arrow_as_drawn(tfdata.get("graphdict", {}), src, dst)
    if not arrow:
        return (
            f"{where} there is no arrow between them. A label never "
            "adds an arrow; add it to the graph first."
        )
    if _touches_container(*arrow, containers):
        return f"{where} arrows to containers are not drawn."
    if label:
        origin, target = arrow
        node_metadata = tfdata["meta_data"].setdefault(origin, {})
        node_metadata.setdefault("edge_labels", []).insert(0, {target: str(label)})
    return None


def _labels_by_arrow(connect: Dict[str, Any]) -> Iterator[Tuple[str, Any, Any]]:
    """Each (source, target, label) of a ``connect`` section."""
    for src, entries in connect.items():
        for entry in entries if isinstance(entries, list) else [entries]:
            pairs = entry.items() if isinstance(entry, dict) else [(entry, "")]
            for dst, label in pairs:
                yield src, dst, label


def apply_edge_labels(
    tfdata: Dict[str, Any], connect: Optional[Dict[str, Any]]
) -> List[str]:
    """Label arrows the graph already has, from a ``connect`` section.

    For a graph, ``connect`` only labels: an entry names an arrow in either
    direction and never adds one. Labels given here win over earlier ones
    for the same arrow. Returns a warning for each label that is not drawn.
    """
    if not connect:
        return []
    if not isinstance(connect, dict):
        raise helpers.TerravisionError(
            "connect must map each source node to a list of {target: label}."
        )
    containers = _container_types()
    tfdata.setdefault("meta_data", {})
    found = []
    for src, dst, label in _labels_by_arrow(connect):
        problem = _label_arrow(tfdata, src, dst, label, containers)
        if problem:
            found.append(problem)
    return found


def check_attribute_updates(update: Any, what: str = "update") -> Dict[str, Any]:
    """Check the shape of an ``update`` section (or MCP ``attributes``).

    Raises:
        helpers.TerravisionError: When it is not an object mapping each node
            to an object of attributes.
    """
    example = '{"aws_subnet.public~1": {"cidr_block": "10.0.1.0/24"}}'
    if not isinstance(update, dict) or not update:
        raise helpers.TerravisionError(
            f"Invalid {what}: expected a non-empty object mapping each node to "
            f"its attributes, such as {example}."
        )
    for node, attrs in update.items():
        if not isinstance(node, str) or not node:
            raise helpers.TerravisionError(
                f"Invalid {what} key {node!r}: name a node, such as "
                "aws_subnet.public~1."
            )
        if not isinstance(attrs, dict) or not attrs:
            raise helpers.TerravisionError(
                f"The {what} for {node!r} must be a non-empty object of "
                f'attributes, such as {{"cidr_block": "10.0.1.0/24"}}.'
            )
    return update


def _nodes_named(name: str, nodes: set) -> List[str]:
    """Nodes an ``update`` key names, as ``modify_metadata`` matches them.

    A key with ``*`` matches every node containing the text before the
    ``*``. Otherwise the key names a node, or every numbered copy of it
    (``aws_subnet.public`` names ``aws_subnet.public~1`` and ``~2``), as a
    Terraform resource with count does.
    """
    if "*" in name:
        prefix = name.split("*")[0]
        return sorted(n for n in nodes if prefix in n)
    if name in nodes:
        return [name]
    return sorted(n for n in nodes if n.split("~")[0] == name)


def apply_attribute_updates(
    tfdata: Dict[str, Any], update: Optional[Dict[str, Any]]
) -> List[str]:
    """Set attributes on nodes the graph already has, from an ``update`` section.

    Used for graph (.tvg.json) sources, which are drawn as written: an update
    never adds a node. Values go to ``tfdata["meta_data"]``, where the drawing
    reads them (``cidr_block`` on aws_subnet, for instance, puts the range in
    the box's label). ``edge_labels`` label existing arrows, as ``connect``
    does. Returns a warning for each name that matches no node, and for each
    label that is not drawn.

    Raises:
        helpers.TerravisionError: When the section has the wrong shape.
    """
    if not update:
        return []
    check_attribute_updates(update)
    graph = tfdata.get("graphdict", {})
    nodes = set(graph) | {t for targets in graph.values() for t in targets}
    metadata = tfdata.setdefault("meta_data", {})
    found = []
    for name, attrs in update.items():
        targets = _nodes_named(name, nodes)
        if not targets:
            found.append(_update_not_applied(name, nodes))
            continue
        for node in targets:
            for attr, value in attrs.items():
                if attr == "edge_labels":
                    found += apply_edge_labels(tfdata, {node: value})
                else:
                    metadata.setdefault(node, {})[attr] = copy.deepcopy(value)
    return found


# Annotation sections a graph file can take. A graph is drawn exactly as
# written, so a graph file may use every section except those that change
# its structure (GRAPH_STRUCTURAL_KEYS), which belong in the graph itself.
# connect only labels arrows the graph already has; update only sets
# attributes on nodes it already has.
GRAPH_ANNOTATION_KEYS = (
    "format",
    "title",
    "flows",
    "connect",
    "update",
    "fontsize",
    "iconsize",
    "generated_by",
)

# Sections that add, remove or disconnect nodes, refused for a graph.
GRAPH_STRUCTURAL_KEYS = ("add", "remove", "disconnect")


def load_graph_annotations(path: str, graph: Dict[str, List[str]]) -> Dict[str, Any]:
    """Load an ``--annotate`` file for a graph (.tvg.json) source.

    Prints a warning for each flow step that will draw no badge. Edge labels
    in ``connect`` are applied by :func:`apply_edge_labels`, and attributes
    in ``update`` by :func:`apply_attribute_updates`.

    Raises:
        helpers.TerravisionError: For an unreadable file, a section that
            changes the graph (GRAPH_STRUCTURAL_KEYS) or is unknown, or
            malformed flows or updates.
    """
    import yaml

    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
    except (OSError, yaml.YAMLError) as e:
        raise helpers.TerravisionError(f"Cannot read annotation file {path}: {e}")
    if not isinstance(loaded, dict):
        raise helpers.TerravisionError(
            f"Annotation file {path} must be a YAML mapping."
        )
    loaded = helpers.rename_nodes(loaded, helpers.internal_name)
    structural = sorted(k for k in GRAPH_STRUCTURAL_KEYS if k in loaded)
    if structural:
        raise helpers.TerravisionError(
            f"{path} has {', '.join(structural)}, which a graph file does not "
            "take: adding, removing or disconnecting nodes changes the graph, "
            "so change the graph itself instead (connect is allowed, to label "
            "arrows the graph already has, and update, to set attributes on "
            f"its nodes). Allowed here: {', '.join(GRAPH_ANNOTATION_KEYS)}."
        )
    other = sorted(str(k) for k in set(loaded) - set(GRAPH_ANNOTATION_KEYS))
    if other:
        raise helpers.TerravisionError(
            f"{path} has {', '.join(other)}, which is not an annotation "
            f"section. Allowed here: {', '.join(GRAPH_ANNOTATION_KEYS)}."
        )
    if "update" in loaded:
        check_attribute_updates(loaded["update"])
    fmt = loaded.get("format")
    if fmt is not None and str(fmt) not in SUPPORTED_ANNOTATION_FORMATS:
        raise helpers.TerravisionError(
            f"{path} declares unsupported format {fmt!r}. Accepted: "
            f"{', '.join(sorted(SUPPORTED_ANNOTATION_FORMATS))}."
        )
    if "flows" in loaded:
        check_flows(loaded["flows"])
        for warning in flow_warnings(loaded["flows"], graph):
            click.echo(click.style(f"  WARNING: {warning}", fg="yellow"))
    return loaded
