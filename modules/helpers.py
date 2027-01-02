"""Helper functions module for TerraVision.

This module provides utility functions for string manipulation, resource name
processing, variable replacement, graph operations, and Terraform-specific
data extraction and transformation.
"""

import functools
import html
import ipaddress
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path
from sys import exit
from typing import Dict, List, Any, Tuple, Optional, Union

import click

import modules.config_loader as config_loader
import modules.helpers as helpers
from modules.provider_detector import PROVIDER_PREFIXES
from modules.config_loader import load_config
from modules.provider_detector import get_provider_for_resource

# When True, pretty_name() returns the raw Terraform resource name unchanged.
# Set by the CLI --use-tf-names flag.
USE_TF_NAMES: bool = False

# When True, pretty_name() prefers the resource's `name` metadata attribute
# (the actual deployed name) over the generated label. Falls back to the
# default pretty_name if `name` is missing or computed ("known after apply").
# Set by the CLI --use-resource-names flag.
USE_RESOURCE_NAMES: bool = False
_RESOURCE_ORIGINAL_META: Optional[Dict[str, Any]] = None


def output_file_matches_module(
    filepath: str, module_name: str, tfdata: Dict[str, Any]
) -> bool:
    """Check whether an all_output file path belongs to a given module.

    Supports two conventions:
    1. Remote modules: path contains ';module_name;' (e.g. cache/repo;keyvault;/outputs.tf)
    2. Local modules:  module_source_dict maps module_name to a directory that is a
       prefix of the file path (e.g. /home/user/infra/modules/keyvault -> outputs.tf)
    """
    # Remote-module convention
    if f";{module_name};" in filepath:
        return True
    # Local-module convention via module_source_dict
    source_dict = tfdata.get("module_source_dict", {})
    if module_name in source_dict:
        source_path = source_dict[module_name]
        # Normalise to avoid trailing-slash mismatches
        if filepath.startswith(os.path.normpath(source_path) + os.sep):
            return True
    return False


def _get_provider_config_constants(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Load provider-specific configuration constants from tfdata.

    Args:
        tfdata: Terraform data dictionary with provider_detection

    Returns:
        Dictionary with provider-specific constants
    """
    from modules.provider_detector import get_primary_provider_or_default

    provider = get_primary_provider_or_default(tfdata)
    config = config_loader.load_config(provider)
    provider_upper = provider.upper()

    return {
        "REVERSE_ARROW_LIST": getattr(
            config, f"{provider_upper}_REVERSE_ARROW_LIST", []
        ),
        "IMPLIED_CONNECTIONS": getattr(
            config, f"{provider_upper}_IMPLIED_CONNECTIONS", {}
        ),
        "GROUP_NODES": getattr(config, f"{provider_upper}_GROUP_NODES", []),
        "CONSOLIDATED_NODES": getattr(
            config, f"{provider_upper}_CONSOLIDATED_NODES", []
        ),
        "NODE_VARIANTS": getattr(config, f"{provider_upper}_NODE_VARIANTS", {}),
        "SPECIAL_RESOURCES": getattr(config, f"{provider_upper}_SPECIAL_RESOURCES", {}),
        "ACRONYMS_LIST": getattr(config, f"{provider_upper}_ACRONYMS_LIST", []),
        "NAME_REPLACEMENTS": getattr(config, f"{provider_upper}_NAME_REPLACEMENTS", {}),
    }


# List of dictionary sections to output in log
output_sections = ["locals", "module", "resource", "data", "output"]


def extract_json_from_string(text: str) -> dict:
    """Extract JSON object from text, handling code blocks and raw JSON."""
    # Try code block with json marker
    match = re.search(r"```json\s*(\{.*\})\s*```", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass

    # Try code block without marker
    match = re.search(r"```\s*(\{.*\})\s*```", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass

    # Try finding raw JSON object
    match = re.search(r"(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass

    return {}


def check_for_domain(string: str) -> bool:
    """Check if string contains a domain extension.

    Args:
        string: String to check for domain extensions

    Returns:
        True if domain extension found
    """
    exts = [".com", ".net", ".org", ".io", ".biz"]
    for dot in exts:
        if dot in string and not string.startswith("."):
            return True
    return False


class TerravisionError(Exception):
    """Raised on user-facing pipeline failures.

    Carries optional partial tfdata so a debug dump can be written from the
    failure point. Use this instead of bare `exit()` so callers can present
    a clean error and (when --debug) export whatever state was built.
    """

    def __init__(self, message: str, tfdata: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.tfdata = tfdata


# Run limits, so a run that has gone wrong stops with an error instead of
# working for hours (issue #294: count copies multiplied into tens of
# thousands of nodes and a draw never finished).
DEFAULT_MAX_NODES = 10000
DEFAULT_TIMEOUT_MINUTES = 20
STALL_ADVICE = (
    "Rerun with --debug, which writes tfdata.json to the current folder, and "
    "attach it to an issue at https://github.com/patrickchugh/terravision/issues "
    "after replacing sensitive values (account IDs, domains, IP ranges, names)."
)


def _env_number(name: str, default: float) -> float:
    """A numeric environment variable, or the default when unset or invalid."""
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def max_graph_nodes() -> int:
    """Most nodes a diagram may grow to (TV_MAX_NODES; 0 means no limit)."""
    return int(_env_number("TV_MAX_NODES", DEFAULT_MAX_NODES))


def timeout_minutes() -> float:
    """Longest the graph-building steps may run (TV_TIMEOUT_MINUTES; 0 = none)."""
    return _env_number("TV_TIMEOUT_MINUTES", DEFAULT_TIMEOUT_MINUTES)


def check_node_budget(
    planned: Dict[str, int], tfdata: Dict[str, Any], step: str
) -> None:
    """Stop before a step makes more nodes than any diagram can show.

    Args:
        planned: Nodes the step is about to add, per resource
        tfdata: Terraform data, attached to the error for the --debug dump
        step: What the step does, for the message
    """
    limit = max_graph_nodes()
    total = len(tfdata.get("graphdict", {})) + sum(planned.values())
    if limit <= 0 or total <= limit:
        return
    largest = sorted(planned.items(), key=lambda item: -item[1])[:5]
    listing = "\n".join(f"    {name}: {count}" for name, count in largest)
    raise TerravisionError(
        f"Stopped: {step} would make the diagram {total} nodes, over the limit "
        f"of {limit} (TV_MAX_NODES). The largest counts:\n{listing}\n"
        f"This usually means TerraVision read a count wrongly. {STALL_ADVICE}",
        tfdata,
    )


class time_limit:
    """Stop the steps inside the block with an error once they run too long.

    A timer interrupts the main thread, the way Ctrl+C would, and the
    interruption becomes a TerravisionError naming the step that was running
    (``progress["step"]``). Off outside the main thread, where Python cannot
    interrupt, and when TV_TIMEOUT_MINUTES is 0.

    A program a shell script starts with ``&`` ignores interrupts, the timer's
    too. There, only the timer's gets through while the block runs.
    """

    def __init__(self, progress: Dict[str, Any]) -> None:
        self.progress = progress
        self.minutes = timeout_minutes()
        self.timer: Optional[Any] = None
        self.fired = False
        self.active = False
        self.ignored_interrupts = False

    def _only_ours(self, signum: int, frame: Any) -> None:
        """Interrupt for the timer; ignore Ctrl+C, as before the block."""
        if self.fired:
            raise KeyboardInterrupt

    def __enter__(self) -> "time_limit":
        import signal
        import threading

        if self.minutes > 0 and threading.current_thread() is threading.main_thread():
            self.lock = threading.Lock()
            self.active = True
            if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
                self.ignored_interrupts = True
                signal.signal(signal.SIGINT, self._only_ours)
            self.timer = threading.Timer(self.minutes * 60, self._fire)
            self.timer.daemon = True
            self.timer.start()
        return self

    def _fire(self) -> None:
        import _thread

        with self.lock:
            if self.active:
                self.fired = True
                _thread.interrupt_main()

    def __exit__(self, exc_type, exc, tb) -> bool:
        import signal

        if self.timer is None:
            return False
        with self.lock:
            self.active = False
        self.timer.cancel()
        if self.ignored_interrupts:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        if exc_type is KeyboardInterrupt and self.fired:
            minutes = f"{self.minutes:g}"
            raise TerravisionError(
                f"Stopped: step '{self.progress.get('step')}' was still running "
                f"after {minutes} minutes (TV_TIMEOUT_MINUTES). {STALL_ADVICE}",
                self.progress.get("tfdata"),
            ) from None
        return False


def export_tfdata(tfdata: Dict[str, Any]) -> None:
    """Export Terraform data dictionary to tfdata.json for debugging.

    Tolerant of partial state: missing keys and non-serializable values are
    skipped so early-failure dumps still produce a usable file.
    """
    if "tempdir" in tfdata and tfdata["tempdir"] is not None:
        tfdata["tempdir"] = str(tfdata["tempdir"])
    out_path = (Path.cwd() / "tfdata.json").resolve()
    with open(out_path, "w") as file:
        json.dump(tfdata, file, indent=4, default=str)
    click.echo(
        click.style(
            f"\nINFO: Debug flag used. Current state has been written to {out_path}\n",
            fg="yellow",
            bold=True,
        )
    )


def find_bidirectional_links(tfdata: dict):
    """Detect 2-node bidirectional links (A->B and B->A) and store them.

    Instead of removing circular references, marks them so drawing.py can
    render them as two-way arrows in Graphviz.

    Args:
        tfdata: Dictionary containing 'graphdict' with node relationships

    Returns:
        dict: Updated tfdata with 'bidirectional_edges' set of frozenset pairs
    """
    graphdict = tfdata.get("graphdict", {})

    # Some links are two-way by nature and only ever appear once in the graph,
    # because Terraform expresses a dependency in one direction. Declared per
    # provider so the rule is not Azure-specific.
    from modules.provider_detector import get_primary_provider_or_default

    provider = get_primary_provider_or_default(tfdata)
    config = config_loader.load_config(provider)
    always_two_way = tuple(
        getattr(config, f"{provider.upper()}_BIDIRECTIONAL_NODES", [])
    )
    outbound_only = tuple(
        getattr(config, f"{provider.upper()}_OUTBOUND_ONLY_NODES", [])
    )

    def of_type(node: str, types: Tuple[str, ...]) -> bool:
        return get_no_module_name(node).startswith(types)

    # A NAT, and the address it sends traffic out from
    outbound = {n for n in graphdict if of_type(n, outbound_only)}
    for node in list(outbound):
        outbound.update(t for t in graphdict[node] if not of_type(t, always_two_way))

    bidirectional = mutual_pairs(graphdict)
    for node_a in graphdict:
        for node_b in graphdict[node_a]:
            ends = {node_a, node_b}
            if any(of_type(n, always_two_way) for n in ends) and not ends & outbound:
                bidirectional.add(frozenset(ends))

    tfdata["bidirectional_edges"] = bidirectional
    return tfdata


def mutual_pairs(graphdict: dict) -> set:
    """Pairs of nodes that each list the other, as frozensets.

    Such a pair is drawn as one line with arrowheads at both ends, whether
    the graph came from Terraform or from a graph file.
    """
    return {
        frozenset((node_a, node_b))
        for node_a, targets in graphdict.items()
        for node_b in targets
        if node_b != node_a and node_a in graphdict.get(node_b, [])
    }


# def remove_recursive_links(tfdata: dict):
#     """Remove 2-node circular references from the graph.

#     Detects and removes bidirectional links between two nodes (A->B and B->A)
#     to prevent rendering issues. Longer cycles (A->B->C->A) are preserved.

#     For consolidated nodes (API Gateway, CloudWatch, etc. that are merged from
#     multiple sub-resources), prefers to keep their OUTGOING connections by
#     removing the incoming connection from the other node instead.

#     Args:
#         tfdata: Dictionary containing 'graphdict' with node relationships

#     Returns:
#         dict: Updated tfdata with circular references removed from graphdict
#     """
#     graphdict = tfdata.get("graphdict")
#     circular = find_circular_refs(graphdict)

#     # Load consolidated node names from config
#     config_constants = _get_provider_config_constants(tfdata)
#     consolidated_nodes = config_constants.get("CONSOLIDATED_NODES", [])

#     # Build set of consolidated node resource names (the merged names like "aws_api_gateway_integration.gateway")
#     consolidated_names = set()
#     for consolidated in consolidated_nodes:
#         for prefix, config in consolidated.items():
#             consolidated_names.add(config.get("resource_name", ""))

#     def is_consolidated_node(node: str) -> bool:
#         """Check if node is a consolidated node (the merged target, not a source)."""
#         return node in consolidated_names

#     if circular:
#         click.echo(
#             click.style(
#                 f"\nINFO: Found {len(circular)} 2-node circular references in the graph. These will be removed to prevent rendering issues.\n",
#                 fg="yellow",
#                 bold=True,
#             )
#         )
#         # Remove one direction of each bidirectional link
#         for i, cycle in enumerate(circular, 1):
#             print(f"  {i}. {' -> '.join(cycle)}")
#             node_b = cycle[-1]
#             node_a = cycle[-2]

#             # For consolidated nodes, keep their outgoing connections
#             # (remove incoming connection from other node instead)
#             node_a_consolidated = is_consolidated_node(node_a)
#             node_b_consolidated = is_consolidated_node(node_b)

#             if node_a_consolidated and not node_b_consolidated:
#                 # node_a is consolidated, keep its outgoing, remove node_b's connection to it
#                 if node_a in graphdict.get(node_b, []):
#                     graphdict[node_b].remove(node_a)
#                     click.echo(
#                         click.style(
#                             f"  Removed link from {node_b} to {node_a} (keeping consolidated node outgoing)",
#                             fg="white",
#                         )
#                     )
#             elif node_b_consolidated and not node_a_consolidated:
#                 # node_b is consolidated, keep its outgoing, remove node_a's connection to it
#                 if node_b in graphdict.get(node_a, []):
#                     graphdict[node_a].remove(node_b)
#                     click.echo(
#                         click.style(
#                             f"  Removed link from {node_a} to {node_b} (keeping consolidated node outgoing)",
#                             fg="white",
#                         )
#                     )
#             else:
#                 # Neither or both consolidated - default behavior
#                 if node_b in graphdict.get(node_a, []):
#                     graphdict[node_a].remove(node_b)
#                     click.echo(
#                         click.style(
#                             f"  Removed link from {node_a} to {node_b}",
#                             fg="white",
#                         )
#                     )
#     return tfdata


def find_circular_refs(graph):
    """Find 2-node circular references (A->B->A) in the dependency graph.

    Only detects direct bidirectional links between two nodes. Longer cycles
    like A->B->C->A are not detected or reported.

    Args:
        graph: Dictionary where keys are nodes and values are lists of connected nodes

    Returns:
        list: List of cycles, each represented as [node_a, node_b, node_a]
    """
    circular_refs = []
    seen = set()

    # Check each node and its connections
    for node_a in graph:
        if node_a not in graph:
            continue
        for node_b in graph[node_a]:
            # Check if node_b also connects back to node_a
            if node_b in graph and node_a in graph[node_b]:
                # Use sorted tuple to avoid duplicate detection (A->B and B->A are the same cycle)
                cycle_key = tuple(sorted([node_a, node_b]))
                if cycle_key not in seen:
                    seen.add(cycle_key)
                    circular_refs.append([node_a, node_b, node_a])

    return circular_refs


def process_graphdict(relations_graphdict: Dict[str, Any]) -> Dict[str, Any]:
    """Remove module prefixes from graph dictionary keys and values.

    Args:
        relations_graphdict: Graph dictionary with module-prefixed names

    Returns:
        Processed dictionary with module prefixes removed
    """
    processed_dict = {}
    for key, value in relations_graphdict.items():
        processed_dict[get_no_module_name(key)] = relations_graphdict[key]
        processed_value = []
        for item in value:
            processed_value.append(get_no_module_name(item))
        processed_dict[get_no_module_name(key)] = processed_value
    return processed_dict


def get_no_module_name(node: str) -> Optional[str]:
    """Remove module prefix from resource name.

    Args:
        node: Resource name potentially with module prefix

    Returns:
        Resource name without module prefix
    """
    if not node:
        return
    if "module." in node:
        parts = _address_parts(node)
        no_module_name = parts[-2] + "." + parts[-1]
    else:
        no_module_name = node
    return no_module_name


def _address_parts(address: str) -> List[str]:
    """Split a resource address on the dots between its parts.

    Dots inside an index or a for_each key are part of the name, not
    separators: ``module.sg.aws_vpc_security_group_egress_rule.this["0-0.0.0.0/0"]``
    has four parts, not seven. Splitting on every dot made "0" the type.
    """
    parts, current, depth, quoted = [], [], 0, False
    for char in address:
        if char == '"':
            quoted = not quoted
        elif not quoted and char == "[":
            depth += 1
        elif not quoted and char == "]":
            depth = max(0, depth - 1)
        if char == "." and depth == 0 and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def module_address(node: str) -> str:
    """The module instance a node sits in, keys included; "" at the top level.

    ``module.per_team["a"].aws_s3_bucket.this`` -> ``module.per_team["a"]``
    """
    parts = _address_parts(node)
    scope = []
    while len(parts) > 2 and parts[0] == "module":
        scope.extend(parts[:2])
        parts = parts[2:]
    return ".".join(scope)


def has_own_index(node: str) -> bool:
    """Whether the resource itself has a count index or for_each key.

    ``aws_s3_bucket.this[0]`` does; ``module.per_team["a"].aws_s3_bucket.this``
    does not, since that key belongs to the module call.
    """
    return "[" in _address_parts(node.split("~")[0])[-1]


def without_own_index(node: str) -> str:
    """Drop a resource's own count index or for_each key and its ~N suffix.

    Module keys stay: ``module.per_team["a"].aws_s3_bucket.this[0]~1`` ->
    ``module.per_team["a"].aws_s3_bucket.this``. Cutting at the first "["
    instead gave ``module.per_team``, which every resource of every instance
    of that module call starts with (issue #294).
    """
    parts = _address_parts(node.split("~")[0])
    parts[-1] = parts[-1].split("[", 1)[0]
    return ".".join(parts)


@functools.lru_cache(maxsize=None)
def _group_types() -> frozenset:
    """Every provider's container types, drawn as boxes."""
    found: set = set()
    for provider in ("aws", "azure", "gcp"):
        config = config_loader.load_config(provider)
        for name in ("GROUP_NODES", "LOGICAL_GROUP_NODES"):
            found |= set(getattr(config, f"{provider.upper()}_{name}", []))
    return frozenset(found)


# What a node is inside, and what it connects to (issue #247). graphdict keeps
# both in the same lists: a link from a group to a node is containment, and
# any other is a connection. These match whole names, unlike list_of_parents,
# which also matches names that start the same.


def is_group(node: str) -> bool:
    """Whether a node is a container, drawn as a box: a VPC, subnet, zone..."""
    return get_no_module_name(node).split(".")[0] in _group_types()


def containers_of(graph: Dict[str, List[str]], node: str) -> List[str]:
    """Every group that directly holds ``node``.

    Before resources are numbered, one can be in several subnets at once.
    """
    return [g for g, held in graph.items() if node in held and is_group(g)]


def parent_of(graph: Dict[str, List[str]], node: str) -> Optional[str]:
    """The one group that holds ``node``, or None at the top level.

    For use after create_multiple_resources(), when a node is in one box only.

    Raises:
        ValueError: If more than one group holds it.
    """
    found = containers_of(graph, node)
    if len(found) > 1:
        raise ValueError(f"{node} is in more than one group: {', '.join(found)}")
    return found[0] if found else None


def children_of(graph: Dict[str, List[str]], group: str) -> List[str]:
    """What a group directly holds; nothing for a node that is not a group."""
    return list(graph.get(group, [])) if is_group(group) else []


def connections_of(graph: Dict[str, List[str]], node: str) -> List[str]:
    """What a node has arrows to: not what it contains, and not groups."""
    if is_group(node):
        return []
    return [target for target in graph.get(node, []) if not is_group(target)]


def attribute_at(metadata: Any, path: str) -> Any:
    """An attribute by its dotted path; a nested block is read at its first."""
    for name in path.split("."):
        if isinstance(metadata, list):
            metadata = metadata[0] if metadata else None
        if not isinstance(metadata, dict):
            return None
        metadata = metadata.get(name)
    return metadata


def nodes_named_by(nodes: List[str], references: List[Any]) -> List[str]:
    """Those of ``nodes`` whose resource address appears in the references.

    On a plan against empty state no subnet has an id yet, so matching by id
    makes every subnet a match, and an autoscaling group set to
    ``aws_subnet.private[*].id`` was expanded into the public and data
    subnets too. The HCL expression still names the resource:
    ``aws_subnet.private[*].id``, ``[for s in aws_subnet.private : s.id]``
    and ``[aws_subnet.private_a.id, aws_subnet.private_b.id]`` all name their
    subnets. Returns an empty list when no such resource is named, for
    example for a data source or a resolved list of ids.
    """
    addresses = {n: get_no_module_name(without_own_index(n)) for n in nodes}
    types = {address.split(".")[0] for address in addresses.values()}
    named = {
        ".".join(found.split(".")[-2:])
        for reference in references
        for found in extract_terraform_resource(str(reference))
        if found.split(".")[-2] in types
    }
    return sorted(n for n, address in addresses.items() if address in named)


_CIDR_ATTRIBUTES = {
    "aws_vpc": "cidr_block",
    "aws_subnet": "cidr_block",
    "azurerm_virtual_network": "address_space",
    "azurerm_subnet": "address_prefixes",
    "google_compute_subnetwork": "ip_cidr_range",
}


def _cidr_text(value: Any) -> str:
    """Return a CIDR value as label text, or "" when it is not one.

    Takes a CIDR string or a list of them (Azure ``address_space``). Anything
    else, such as ``True`` for a value known only after apply or a raw HCL
    expression, gives "".
    """
    values = value if isinstance(value, list) else [value]
    found = []
    for v in values:
        if not isinstance(v, str) or "/" not in v:
            continue
        try:
            ipaddress.ip_network(v.strip(), strict=False)
        except ValueError:
            continue
        found.append(v.strip())
    return ", ".join(found)


def _annotated_attribute(resource: str, attr: str, tfdata: Dict[str, Any]) -> Any:
    """Return the value an annotation ``update`` sets for ``attr``, or None.

    Matches as ``modify_metadata`` does: a key with ``*`` matches every node
    containing the text before it, and a name without ``~N`` also names its
    numbered copies. An exact name beats its base name, which beats a
    wildcard. A node renamed to a variant (aws_lb.web drawn as aws_alb.web)
    also answers to the name the annotation file used, but its drawn name
    wins.
    """
    updates = (tfdata.get("annotations") or {}).get("update")
    if not isinstance(updates, dict):
        return None
    names = [resource, *_variant_sources(resource, tfdata)]
    found = None
    for key, attrs in updates.items():
        if (
            isinstance(key, str)
            and "*" in key
            and any(key.split("*")[0] in n for n in names)
            and isinstance(attrs, dict)
            and attr in attrs
        ):
            found = attrs[attr]
    for name in reversed(names):
        for key in (name.split("~")[0], name):
            attrs = updates.get(key)
            if isinstance(attrs, dict) and attr in attrs:
                found = attrs[attr]
    return found


def _variant_sources(resource: str, tfdata: Dict[str, Any]) -> List[str]:
    """Names a node may have had before handle_variants renamed it.

    handle_variants() swaps the type for its variant and keeps the rest of
    the address, so ``module.x.aws_alb.web~1`` may have been
    ``module.x.aws_lb.web~1``. Only types listed in the provider's
    NODE_VARIANTS are considered.
    """
    if not tfdata.get("provider_detection"):
        return []
    parts = resource.split(".")
    if len(parts) < 2:
        return []
    try:
        variants = _get_provider_config_constants(tfdata)["NODE_VARIANTS"]
    except Exception:  # noqa: BLE001 - no config means no variants
        return []
    return [
        ".".join(parts[:-2] + [original, parts[-1]])
        for original, choices in variants.items()
        if isinstance(choices, dict) and parts[-2] in variant_types(choices)
    ]


def variant_types(choices: Dict[str, Any]) -> List[str]:
    """The variant types one NODE_VARIANTS entry can rename a node to.

    Either form: {keyword: variant} or {"attribute": ..., "values":
    {value: variant}}.
    """
    if "attribute" in choices:
        return list(choices["values"].values())
    return list(choices.values())


def _cidr_of(resource: str, attr: str, tfdata: Dict[str, Any]) -> str:
    """CIDR text of ``attr`` on ``resource``, from the best source.

    An annotation ``update`` wins. Otherwise the plan (``original_metadata``)
    is used, as ``meta_data`` may hold raw HCL expressions after
    read_tfsource; and where the plan has no CIDR (a node an annotation
    added, a graph file) ``meta_data``, which annotations write to.
    """
    text = _cidr_text(_annotated_attribute(resource, attr, tfdata))
    if text:
        return text
    for view in ("original_metadata", "meta_data"):
        meta = (tfdata.get(view) or {}).get(resource)
        if isinstance(meta, dict):
            text = _cidr_text(meta.get(attr))
            if text:
                return text
    return ""


def get_cidr_label(resource: str, tfdata: Dict[str, Any]) -> str:
    """Get CIDR range string for a resource if available."""
    resource_type = get_no_module_name(resource).split(".")[0]
    attr_name = _CIDR_ATTRIBUTES.get(resource_type)
    if not attr_name:
        return ""
    value = _cidr_of(resource, attr_name, tfdata)
    if not value:
        return ""
    # Append secondary CIDRs from vpc_ipv4_cidr_block_association children
    if resource_type == "aws_vpc":
        for child in tfdata.get("graphdict", {}).get(resource, []):
            child_type = get_no_module_name(child).split(".")[0]
            if child_type == "aws_vpc_ipv4_cidr_block_association":
                extra = _cidr_of(child, "cidr_block", tfdata)
                if extra:
                    value = f"{value}, {extra}"
    return value


def extract_subfolder_from_repo(source_url: str) -> Tuple[str, str]:
    """Extract repo URL and subfolder from a string.

    Handles URLs like 'https://github.com/user/repo.git//code/02-one-server'.

    Args:
        source_url: Git repository URL potentially with subfolder

    Returns:
        Tuple of (repo_url, subfolder) - subfolder is empty string if none exists
    """
    # Find the subfolder separator // after the protocol
    if source_url.count("//") > 1:
        # Split on the second occurrence of //
        protocol_end = source_url.find("//") + 2
        remaining = source_url[protocol_end:]
        if "//" in remaining:
            repo_part, subfolder = remaining.split("//", 1)
            repo_url = source_url[:protocol_end] + repo_part
            subfolder = subfolder.rstrip("/")
            return repo_url, subfolder

    # Handle URLs without // but ending in path without .git
    if not source_url.endswith(".git") and "/" in source_url:
        parts = source_url.rstrip("/").split("/")
        if len(parts) > 3:  # protocol://domain/user/repo/subfolder
            repo_url = "/".join(parts[:-1])
            subfolder = parts[-1]
            return repo_url, subfolder

    return source_url, ""


def get_no_module_no_number_name(node: str) -> Optional[str]:
    """Remove module prefix and array indices from resource name.

    Args:
        node: Resource name with potential module prefix and indices

    Returns:
        Cleaned resource name
    """
    if not node:
        return
    if "module." in node:
        no_module_name = node.split(".")[-2] + "." + node.split(".")[-1]
    else:
        no_module_name = node
    no_module_name = no_module_name.split("[")[0]
    return no_module_name


def check_list_for_dash(connections: List[str]) -> bool:
    """Check if all items in list contain numbered suffix (~).

    Args:
        connections: List of connection strings

    Returns:
        True if all items have ~ suffix
    """
    has_dash = True
    for item in connections:
        if not "~" in item:
            has_dash = False
    return has_dash


def sort_graphdict(graphdict: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Sort graph dictionary keys and connection lists.

    Args:
        graphdict: Graph dictionary to sort

    Returns:
        Sorted graph dictionary
    """
    for key in graphdict:
        graphdict[key].sort()
    return dict(sorted(graphdict.items()))


def url(string: str) -> str:
    """Add https:// protocol if missing from URL.

    Args:
        string: URL string

    Returns:
        URL with protocol
    """
    if string.count("://") == 0:
        return "https://" + string
    return string


def find_nth(string: str, substring: str, n: int) -> int:
    """Find nth occurrence of substring in string.

    Args:
        string: String to search
        substring: Substring to find
        n: Occurrence number (1-indexed)

    Returns:
        Index of nth occurrence
    """
    if n == 1:
        return string.find(substring)
    else:
        return string.find(substring, find_nth(string, substring, n - 1) + 1)


def unique_services(nodelist: List[str]) -> List[str]:
    """Extract unique service types from node list.

    Args:
        nodelist: List of resource names

    Returns:
        Sorted list of unique service types
    """
    service_list = []
    for item in nodelist:
        service = str(item.split(".")[0]).strip()
        service_list.append(service)
    return sorted(set(service_list))


def remove_numbered_suffix(s: str) -> str:
    """Remove numbered suffix (~N) or [N] from resource name.

    Args:
        s: Resource name potentially with suffix

    Returns:
        Resource name without suffix
    """
    s = s.split("~")[0] if "~" in s else s
    return re.sub(r"\[\d+\]", "", s)


def _inside_brackets(text: str, begin: str) -> str:
    """Text from *begin* to its closing bracket, allowing for nested ones."""
    begin_index = text.find(begin)
    start = begin_index + len(begin)
    middle = text[start : text.find(")", begin_index)]
    nested = middle.count("(")
    if nested:
        return text[start : find_nth(text, ")", nested + 1)]
    return middle


def _leading_name(text: str) -> str:
    """The start of *text* up to the first character a name cannot have.

    Only letters, ``_`` and ``~`` count as part of a name, so that variable
    names don't get broken up (useful for extracting variable names and
    locals).
    """
    for i, char in enumerate(text):
        if not char.isalpha() and char not in "_~":
            return text[:i]
    return text


def find_between(
    text: str,
    begin: str,
    end: str,
    alternative: str = "",
    replace: bool = False,
    occurrence: int = 1,
) -> str:
    """Extract text between two delimiters.

    Args:
        text: Source text
        begin: Starting delimiter
        end: Ending delimiter
        alternative: Replacement text if replace=True
        replace: Whether to replace found text
        occurrence: Ignored; the first occurrence is always used

    Returns:
        Text between delimiters or modified text if replace=True
    """
    if not text:
        return
    if begin not in text:
        return text if replace else ""
    if end == ")":
        # Handle Nested Functions with multiple brackets in parameters
        return _inside_brackets(text, begin)
    middle = text.split(begin, 1)[1].split(end, 1)[0]
    if end == " ":
        middle = _leading_name(middle)
    if replace:
        return text.replace(begin + middle, alternative, 1)
    return middle


def remove_duplicate_words(string: str) -> str:
    """Remove duplicate words from string.

    Args:
        string: Input string

    Returns:
        String with unique words only
    """
    words = string.split()
    unique_words = set(words)
    unique_words_list = list(unique_words)
    return " ".join(unique_words_list)


def remove_brackets_and_numbers(input_string: str) -> str:
    """Remove square brackets and their contents from string.

    Args:
        input_string: String with brackets

    Returns:
        String without brackets or their contents
    """
    output_string = ""
    in_bracket = False
    for char in input_string:
        if char == "[":
            in_bracket = True
        elif char == "]":
            in_bracket = False
        elif not in_bracket and char not in ["[", "]"]:
            output_string += char
    return output_string


def _wrap_tf_name(name: str, max_lines: int = 2, provider: str = "") -> str:
    """Wrap a full Terraform address across lines on `.` boundaries.

    Shows the address exactly as written, ``module.`` path and all - it is
    requested precisely because the module path carries information the
    prettified label throws away. TF names have no spaces, so the whitespace
    wrapper cannot split them; dot-separated segments are packed greedily
    instead, and anything past the last row ends in an ellipsis.

    *max_lines* of 0 means unlimited, which is what cluster captions want:
    shiftLabel.gvpr grows a group box to fit its label, so they never overflow.
    """
    max_width = _card_chars(provider)
    if len(name) <= max_width:
        return name
    parts = name.split(".")
    lines: List[str] = []
    current = ""
    for p in parts:
        candidate = f"{current}.{p}" if current else p
        if len(candidate) > max_width and current:
            # Keep the dot at end of the wrapped line so the full name
            # remains readable if newlines are ever collapsed to spaces
            # (e.g. GCP HTML label rendering).
            lines.append(current + ".")
            current = p
        else:
            current = candidate
    if current:
        lines.append(current)
    # Cap before trimming the rows, or the surplus arrives already ellipsised
    # and the last row ends up with two sets of dots in it.
    if max_lines and len(lines) > max_lines:
        # Keep the END of the address on the last row. The head is the module
        # path and resource type, which siblings share; the tail is the
        # identifier that tells them apart, so cutting the tail would render
        # every instance of one for_each block identical.
        rest = "".join(lines[max_lines - 1 :])
        lines = lines[: max_lines - 1] + ["..." + rest[-(max_width - 3) :]]
    # A single segment can still be wider than the card on its own
    return "\n".join(
        l if len(l) <= max_width else l[: max_width - 3] + "..." for l in lines
    )


# Kept in step with the card in resource_classes/azure/__init__.py::_Azure
_AZURE_CARD_INCHES = 3.8


def _card_chars(provider: str = "") -> int:
    """How many characters fit on one row of a node's label.

    Width is read from the live node defaults so --fontsize / --iconsize keep
    working. The 0.55 factor is measured, not guessed: across real labels at
    fontsize 28, Sans-Serif lays out between 0.505 and 0.584 * fontsize per
    character ("Disk Encryption Set" 14.1pt, "abc-POC-LAW-USEast" 16.4pt).
    """
    try:
        from resource_classes import Canvas

        node_pts = float(Canvas._default_node_attrs.get("width", 2.8)) * 72
        fontsize = float(Canvas._default_node_attrs.get("fontsize", 28))
    except Exception:
        node_pts, fontsize = 201.6, 28.0

    # Only Azure draws a card: _Azure gives every node a filled, bordered
    # 3.8in rounded rectangle, so its labels have a visible edge to spill over
    # and that width is a hard budget. AWS and GCP nodes are bare icons
    # (penwidth 0, no fill), so nothing can be overflowed and the only limit is
    # crowding the neighbour or the edge of the box around them. A box sized
    # to one node is only the node's width plus the box margin (50pt for a
    # subnet), so the label may overhang the node by less than that on each
    # side: 1.4 x node width leaves 40pt. The node width already reflects
    # --iconsize, and the margin scales with --fontsize as the node does. The
    # icon's pixel size is not a width on the page, and using it let labels
    # run 24 characters wide and spill over subnet borders.
    if provider.lower() == "azure":
        card_pts = _AZURE_CARD_INCHES * 72
    else:
        card_pts = node_pts * 1.4
    return max(8, int(card_pts / (fontsize * 0.55)))


def _fit_to_card(
    text: str, max_lines: int = 2, provider: str = "", elide: str = "end"
) -> str:
    """Wrap a label to the node card's width, cutting only what cannot wrap.

    Wrapping comes first and truncation is the fallback, so an ellipsis only
    ever appears on a run of text with no break point in it. "Route Table
    Generic" wraps onto two rows; "RT.shared_services.rt_shared_services" is a
    single unbreakable token and has to be cut. _soft_break() is no help for
    the latter - it allows a 40-character line and only breaks on whitespace.

    Width is read from the live node defaults so --fontsize / --iconsize keep
    working. The 0.55 factor is measured, not guessed: across real labels at
    fontsize 28, Sans-Serif lays out between 0.505 and 0.584 * fontsize per
    character ("Disk Encryption Set" 14.1pt, "abc-POC-LAW-USEast" 16.4pt).
    """
    max_chars = _card_chars(provider)

    def cut(w: str) -> str:
        if len(w) <= max_chars:
            return w
        if elide == "middle":
            # Siblings from one for_each block share a long head
            # (generic_rt["security.…) and differ only at the tail, so cutting
            # the end would render them all identical. Keep both ends.
            head = (max_chars - 3) // 2
            return w[:head] + "..." + w[len(w) - (max_chars - 3 - head) :]
        return w[: max_chars - 3].rstrip() + "..."

    lines = []
    for word in text.split():
        if lines and len(lines[-1]) + 1 + len(word) <= max_chars:
            lines[-1] += " " + word
        else:
            lines.append(word)
    lines = [cut(w) for w in lines]

    # Widow control. Greedy wrapping packs the first row full and can strand a
    # short tail on its own - "Route Table Generic" / "Rt" reads as if the name
    # were cut off. Pull one word down so the break lands somewhere sensible.
    if len(lines) > 1 and len(lines[-1]) <= 4 and " " in lines[-2]:
        head, _, moved = lines[-2].rpartition(" ")
        lines[-2], lines[-1] = head, f"{moved} {lines[-1]}"

    # Past the last row there is nowhere left to put the text, so the sentence
    # ends in an ellipsis rather than growing the card. Everything that did not
    # fit is re-flowed onto the final row first, so the row is filled before it
    # is cut - dropping the surplus wholesale spent the card on the words the
    # siblings share and cut the ones that told them apart.
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [cut(" ".join(lines[max_lines - 1 :]))]
    return "\n".join(lines)


def _soft_break(s: str, soft_at: int = 21, max_len: int = 40) -> str:
    """Insert a soft newline after the nearest word boundary past *soft_at*.

    Does not cut a word. Falls back to a break before *soft_at*, and finally
    to simple truncation if no whitespace exists.
    """
    if len(s) <= soft_at:
        return s if len(s) <= max_len else s[:max_len]
    # prefer first space after soft_at
    after = s.find(" ", soft_at)
    if after != -1 and after <= max_len:
        br = after
    else:
        # fallback to last space before soft_at
        before = s.rfind(" ", 0, soft_at)
        if before != -1:
            br = before
        else:
            return s[:max_len] if len(s) > max_len else s
    return s[:br] + "\n" + s[br + 1 :][: max_len - (1 if br < max_len else 0)]


def _innermost_module_name(name: str) -> str:
    """Return the innermost ``module.<name>`` segment, or ``""``."""
    if "module." not in name:
        return ""
    parts = name.split(".")
    for i in range(len(parts) - 1, -1, -1):
        if parts[i] == "module" and i + 1 < len(parts):
            return parts[i + 1]
    return ""


def _hcl_resource_name(name: str) -> str:
    """The resource label exactly as written in the .tf file.

    ``azurerm_route_table.generic_rt["apps.rt_apps"]`` -> ``generic_rt["apps.
    rt_apps"]``. Splitting on "." is not enough because a for_each key may
    contain dots of its own, so the bracket is peeled off first and the module
    path dropped along with it.
    """
    m = re.match(r"^(?P<addr>[^\[]*?)(?P<key>\[.*\])?(?P<count>~\d+)?$", name)
    if not m:
        return name
    return (
        m.group("addr").split(".")[-1]
        + (m.group("key") or "")
        + (m.group("count") or "")
    )


def _foreach_key_words(name: str) -> str:
    """The for_each key of *name* as spaced words, or "" when there is none.

    ``...generic_rt["shared_services.rt_pvtDmz"]`` -> ``shared services rt
    pvtDmz``, ready to be folded into the human-readable label.
    """
    m = re.search(r'\["([^"]+)"\]', name)
    return " ".join(p for p in re.split(r"[._\-/]+", m.group(1)) if p) if m else ""


def _normalize_resource_name(name: str) -> str:
    """Strip internal prefixes, module paths, numbered suffixes, and indices."""
    name = name.replace("tv_", "")
    for prefix in PROVIDER_PREFIXES.keys():
        name = name.replace(prefix, "")
    name = get_no_module_no_number_name(name)
    name = name.split("~", 1)[0]
    name = name.replace("-", "_")
    return name


def _format_az_label(instance_raw: str, acronyms_list: list) -> str:
    """Format an availability-zone instance name into a human-readable label.

    Example: ``availability_zone_us_east_1a`` → ``Availability Zone US East 1a``
    """
    zone = instance_raw[len("availability_zone_") :]
    parts = [p for p in zone.split("_") if p]
    acronyms = {a.lower(): a for a in acronyms_list if a}
    formatted_parts = []
    for p in parts:
        key = re.sub(r"[^\w]", "", p).lower()
        if not key:
            continue
        if key in acronyms:
            formatted_parts.append(acronyms[key].upper())
            continue
        if key.isalpha() and len(key) == 2:
            formatted_parts.append(key.upper())
            continue
        mpart = re.match(r"^(\d+)([a-zA-Z])$", p)
        if mpart:
            formatted_parts.append(f"{mpart.group(1)}{mpart.group(2).lower()}")
            continue
        formatted_parts.append(p.title())
    return f"Availability Zone {' '.join(formatted_parts)}"


def _resolve_resource_label(
    resource_type: str, instance_raw: str, name_replacements: dict
) -> tuple:
    """Derive the human-readable *left* (type) and *right* (instance) parts.

    Returns ``(left_raw, instance_raw)`` where *left_raw* is the friendly
    resource-type string and *instance_raw* may have been cleared to avoid
    duplication.
    """
    left_raw = name_replacements.get(resource_type, "")
    if left_raw:
        if instance_raw and instance_raw.replace("_", "") == resource_type:
            instance_raw = ""
    else:
        parts = resource_type.split("_")
        servicename = parts[0] if parts else resource_type
        servicename_repl = name_replacements.get(servicename, servicename)
        type_suffix = " ".join(parts[1:]) if len(parts) > 1 else ""
        left_raw = (
            f"{servicename_repl} {type_suffix}".strip()
            if type_suffix
            else servicename_repl
        )
        if instance_raw and (
            instance_raw.replace("_", "").lower() == servicename.lower()
            or instance_raw.replace("_", "").lower()
            == str(servicename_repl).replace(" ", "").lower()
        ):
            instance_raw = ""
    return left_raw, instance_raw


# Product names title-casing would flatten ("Mysql", "Dynamodb"). Matched
# as whole words, before acronyms.
_BRAND_CASING = {
    w.lower(): w
    for w in (
        "MySQL",
        "MariaDB",
        "PostgreSQL",
        "DynamoDB",
        "OpenSearch",
        "BigQuery",
        "ElastiCache",
        "CloudFront",
        "CloudWatch",
        "CloudTrail",
        "CloudFormation",
        "EventBridge",
        "CosmosDB",
        "DocumentDB",
        "MemoryDB",
        "AgentCore",
        "CodeArtifact",
        "CodeCommit",
        "CodeConnections",
        "ExpressRoute",
        "HDInsight",
        "IoT",
        "OpenShift",
        "AlloyDB",
        "DDoS",
        "GitHub",
        "NetApp",
        "OAuth",
        "SaaS",
        "SageMaker",
        "CodeBuild",
        "CodeDeploy",
        "CodePipeline",
        "GuardDuty",
    )
}


def _title_case_dedup(text: str, acronyms_list: list, dedup: bool = True) -> str:
    """Title-case *text* while preserving acronyms.

    With dedup, a word already seen is dropped. That suits the type half of a
    label, whose type suffix often repeats its service name
    (aws_directory_service_directory), but not the name the author chose,
    where a repeat is deliberate ("site to site").
    """
    acronyms = {a.lower(): a for a in acronyms_list if a}
    processed_words = []
    seen: set = set()
    for w in text.split(" "):
        key = re.sub(r"[^\w]", "", w).lower()
        if not key:
            continue
        if key in _BRAND_CASING:
            out = _BRAND_CASING[key]
        else:
            out = acronyms[key].upper() if key in acronyms else w.title()
        if not dedup or out.lower() not in seen:
            seen.add(out.lower())
            processed_words.append(out)
    return " ".join(processed_words).strip()


def _join_type_and_instance(type_label: str, instance_label: str) -> str:
    """The type label, followed by the instance name when it adds anything.

    Words of the instance name that only echo the type are left out
    (aws_iam_role.lambda_role is "Role Lambda", aws_nat_gateway.nat_gw is
    "NAT Gateway Gw", aws_s3_bucket.bucket is "S3 Bucket"). Two kinds of
    repeat are the author's meaning, not an echo, and are kept:

    - a word repeated within the name itself: aws_vpn_connection.site_to_site
      lost its second "Site" and read "VPN Connection Site To";
    - the type's first word, its service name, when it ends the name and so
      completes a phrase: aws_directory_service_directory.active_directory
      read "Directory Service Active", aws_lambda_event_source_mapping
      .sqs_to_lambda "Lambda Event Source Mapping SQS To". The type's last
      word, its head noun, is still dropped there (lambda_role under "Role").
    """
    type_words = type_label.split()
    instance_words = instance_label.split()
    if not type_words:
        return instance_label
    lowered_type = [w.lower() for w in type_words]
    if not instance_words or {w.lower() for w in instance_words} <= set(lowered_type):
        return type_label
    service, head = lowered_type[0], lowered_type[-1]
    last = len(instance_words) - 1
    kept = [
        w
        for i, w in enumerate(instance_words)
        if w.lower() not in lowered_type
        or (w.lower() == service and w.lower() != head and i == last)
    ]
    return " ".join(type_words + kept)


def _service_type_label(name: str, is_group: bool = False) -> str:
    """The service-type half of a label ("Route Table", "Network Interface").

    Reuses pretty_name's own formatting with the resource-name override turned
    off, so the two stay consistent instead of drifting apart.
    """
    global USE_RESOURCE_NAMES
    previous = USE_RESOURCE_NAMES
    USE_RESOURCE_NAMES = False
    try:
        return pretty_name(name, show_title=False, is_group=is_group)
    finally:
        USE_RESOURCE_NAMES = previous


# Pseudo-nodes that stand for a kind of service get its name as a title, the
# way real resources do ("GKE Workload Frontend", like "Cloud SQL Orders").
# Actors such as tv_gcp_users_icon stay as just their name ("Customers").
_PSEUDO_NODE_TITLES = {
    "tv_gcp_k8s_workload": "GKE Workload",
    "tv_azure_entra": "Microsoft Entra ID",
}

# Region boxes read like the provider writes regions: "US East 1", "UK South".
_REGION_TYPES = {"tv_aws_region", "tv_azurerm_region", "tv_gcp_region"}


def _format_region(name: str) -> str:
    """us-east-1 or us_east_1 becomes "US East 1"; two-letter codes are capitals."""
    words = [w for w in re.split(r"[-_\s]+", name) if w]
    return " ".join(
        w.upper() if len(w) == 2 and w.isalpha() else w.title() for w in words
    )


def _deployed_name(name: str, metadata: Dict[str, Any]) -> Any:
    """The ``name`` attribute the resource behind a node was given."""
    resource_name = metadata.get(name, {}).get("name")
    if resource_name:
        return resource_name
    # handle_variants() renames the node but leaves its metadata under the
    # original key, so fall back to the name part
    tail = name.split(".", 1)[-1]
    for key, meta in metadata.items():
        if key.split(".", 1)[-1] == tail:
            return meta.get("name")
    return resource_name


def _deployed_group_label(name: str) -> Optional[str]:
    """A box's caption with its deployed name, or None when that is not known.

    Cluster captions keep the deployed name. shiftLabel.gvpr widens a group
    box to whatever its label needs, so nothing can spill over, and
    "SUBNET.apps.web (10.253.1.0/24)" reads better as a boundary caption than
    the raw address would.
    """
    if _RESOURCE_ORIGINAL_META is None:
        return None
    resource_name = _deployed_name(name, _RESOURCE_ORIGINAL_META)
    if not isinstance(resource_name, str) or not resource_name:
        return None
    service = _service_type_label(name, is_group=True)
    squash = lambda t: re.sub(r"[^a-z0-9]", "", t.lower())
    if not service.strip() or squash(resource_name).startswith(squash(service)):
        return resource_name
    return f"{service}\n{resource_name}"


def _code_name_card(name: str) -> str:
    """A resource card's label: what it is, then what it is called in the code.

    The HCL name is shown verbatim - the whole point of the flag is to name
    the thing you would grep for, so it gets no prettifying, only the
    truncation needed to keep it on its row.
    """
    service = _service_type_label(name)
    prov = get_provider_for_resource(name)
    hcl = _fit_to_card(
        _hcl_resource_name(name), max_lines=1, provider=prov, elide="middle"
    )
    if not service.strip():
        return hcl
    return f"{_fit_to_card(service, max_lines=1, provider=prov)}\n{hcl}"


def _pseudo_node_acronyms(node_type: str) -> List[str]:
    """The acronyms of the cloud a tv_ type is for, such as API, or none."""
    clouds = {"tv_aws": "AWS", "tv_azure": "AZURE", "tv_gcp": "GCP"}
    for prefix, cloud in clouds.items():
        if node_type.startswith(prefix):
            return getattr(load_config(cloud), f"{cloud}_ACRONYMS_LIST")
    return []


def _unknown_provider_label(name: str, show_title: bool) -> str:
    """A simple formatted name, for a node that belongs to no known provider."""
    simple_name = name.split(".")[-1]
    # A numbered copy (~2) reads like the original
    simple_name = simple_name.split("~", 1)[0]
    node_type = get_no_module_name(name).split(".")[0]
    if node_type in _REGION_TYPES:
        return _format_region(simple_name)
    simple_name = _title_case_dedup(
        simple_name.replace("_", " "), _pseudo_node_acronyms(node_type), dedup=False
    )
    title = _PSEUDO_NODE_TITLES.get(node_type)
    return f"{title} {simple_name}" if title and show_title else simple_name


# Instance names that say nothing about the resource
_PLACEHOLDER_NAMES = {"this", "resource"}

# Resource types where the instance name is the only differentiator, so a
# placeholder is replaced with the module's name (e.g.
# aws_lambda_function.this in module.x). Not used when the resource type
# itself is descriptive (e.g. aws_nat_gateway, aws_ecs_service).
_GENERIC_TYPES = {
    "lambda_function",
    "instance",
    "function",
    "bucket",
    "s3_bucket",
    "table",
    "queue",
    "topic",
    "stream",
    "cluster",
    "service",
    "task_definition",
    "subnet",
    "route_table",
    "route_table_association",
    "repository",
    "ecr_repository",
    "db_instance",
    "db_subnet_group",
    "vpc",
}

# Common network-tier abbreviations, expanded for readability
_TIER_WORDS = {
    "pvt": "Private",
    "pub": "Public",
    "vpce": "VPC Endpoint",
}


def _named_by_module(
    resource_type: str, instance_raw: str, innermost_module: str
) -> bool:
    """Whether the module's name says more than the type and a placeholder do."""
    return (
        instance_raw in _PLACEHOLDER_NAMES
        and bool(innermost_module)
        and innermost_module not in _PLACEHOLDER_NAMES
        and resource_type in _GENERIC_TYPES
    )


def _module_words(module: str) -> str:
    """A module's name as words, with its index or for_each key as one of them."""
    # Strip for_each / count index syntax: az1_subnets["pvt-1"] -> az1_subnets_pvt_1
    cleaned_mod = re.sub(r'\["?([^"\]]*)"?\]', r"_\1", module)
    cleaned_mod = re.sub(r"\[(\d+)\]", r"_\1", cleaned_mod)
    tokens = [
        _TIER_WORDS.get(t.lower(), t) for t in re.split(r"[_\- ]+", cleaned_mod) if t
    ]
    return " ".join(tokens).strip()


def _zone_label(instance_raw: str, acronyms_list: list, is_group: bool) -> str:
    """The label of an availability zone.

    A graph names a zone by its region and letter (tv_aws_az.eu_west_1a),
    Terraform mode as availability_zone_eu_west_1a; both read "Availability
    Zone EU West 1a".
    """
    if not instance_raw.startswith("availability_zone_"):
        instance_raw = "availability_zone_" + instance_raw
    az_label = _format_az_label(instance_raw, acronyms_list)
    return az_label if is_group else _soft_break(az_label)


def _provider_label(name: str, provider: str, show_title: bool, is_group: bool) -> str:
    """The label of a known provider's resource: its type, then its own name."""
    # Load provider-specific config
    provider = provider.upper()
    config_constants = load_config(provider)
    name_replacements = getattr(config_constants, f"{provider}_NAME_REPLACEMENTS")
    acronyms_list = getattr(config_constants, f"{provider}_ACRONYMS_LIST")

    # Capture innermost module name before it is stripped
    innermost_module = _innermost_module_name(name)

    # Capture the for_each key before normalising, which throws it away. It is
    # the only thing telling sibling instances apart - every one of the seven
    # generic_rt route tables reduced to the same "Route Table Generic Rt"
    # without it.
    foreach_key = _foreach_key_words(name)

    # Normalize: strip prefixes, modules, suffixes, indices
    name = _normalize_resource_name(name)

    # The instance half is whatever the author called it, so it may contain
    # capitals (DES_keyvault_access, VPN-VNG_Instance0). Restricting it to
    # lowercase made every such resource fall through to the raw string below,
    # losing the "Role Assignment" / "VPN Connection" service name entirely.
    m = re.match(r"^([a-z0-9_]+)(?:\.([A-Za-z0-9_]+))?$", name)
    if not m:
        return name if is_group else name[:40]

    resource_type = m.group(1)
    instance_raw = m.group(2) or ""

    # Replace placeholder instance names; prefer module name when available
    named_by_module = _named_by_module(resource_type, instance_raw, innermost_module)
    if instance_raw in _PLACEHOLDER_NAMES:
        instance_raw = ""

    if resource_type == "az" and instance_raw:
        return _zone_label(instance_raw, acronyms_list, is_group)

    # Build left (type) and right (instance) label parts
    if named_by_module:
        left_part, right_part = _module_words(innermost_module), ""
    else:
        left_part, right_part = (
            part.replace("_", " ").strip()
            for part in _resolve_resource_label(
                resource_type, instance_raw, name_replacements
            )
        )

    # The key rides on the instance half, so show_title=False still yields the
    # bare service type - _service_type_label() depends on that. It replaces
    # the instance label rather than joining it: a for_each block is usually
    # named for the type it builds ("generic_rt"), which is identical across
    # every sibling, so keeping both spent the whole card on the half that
    # cannot tell them apart and truncated the half that can.
    right_part = foreach_key or right_part

    type_label = _title_case_dedup(left_part, acronyms_list)
    instance_label = (
        _title_case_dedup(right_part, acronyms_list, dedup=False) if show_title else ""
    )
    final = _join_type_and_instance(type_label, instance_label)
    if not is_group:
        # _fit_to_card does the wrapping on its own. Breaking with _soft_break
        # first only got in its way: that cuts at a fixed 21 characters with no
        # idea how wide the card is, so "Route Table Rt Apps" was split after "Rt"
        # and the pieces could not be packed back together.
        return _fit_to_card(final, provider=provider)
    if final.lower().startswith("group "):
        return final[6:].strip() + " Group"
    return final


def pretty_name(name: str, show_title=True, is_group=False) -> str:
    """
    Generate clean, human-readable labels for Terraform resource names.

    Examples:
      - aws_cloudfront_distribution.this -> "Cloudfront Distribution"
      - aws_lambda_function.cache_reader -> "Lambda Function - Cache Reader"
      - aws_subnet.cache_a                -> "Subnet - Cache A"
      - aws_efs_mount_target.this         -> "EFS Mount Target"
      - aws_alb.elb~1                     -> "App Load Balancer - ELB"
      - azurerm_virtual_machine.vm        -> "Virtual Machine - VM"
      - google_compute_instance.web       -> "Compute Instance - Web"
      - module.x.module.image_compression_lambda.aws_lambda_function.this
            -> "Image Compression Lambda"

    Args:
        name: The Terraform resource name to format
        show_title: Whether to include instance name after dash
        is_group: If True, skip truncation (for group/cluster labels)

    Trimming: max output length is 40 chars with a soft line-break
    inserted after ~21 characters when the label is longer than that.
    Group labels (is_group=True) are never truncated.
    """
    if not name:
        return ""

    if USE_TF_NAMES:
        # Cluster captions are uncapped - their box grows to fit
        return _wrap_tf_name(
            name,
            max_lines=0 if is_group else 2,
            provider=get_provider_for_resource(name),
        )

    if USE_RESOURCE_NAMES:
        label = _deployed_group_label(name) if is_group else _code_name_card(name)
        if label is not None:
            return label

    skip_keywords = {"null_", "random", "time_sleep", "empty", "blank"}
    if any(k in name for k in skip_keywords):
        return " "

    # tv_aws_az is the documented name for an availability zone and aws_az
    # the older one; both are labelled "Availability Zone <name>".
    name = re.sub(r"(^|\.)tv_aws_az\.", r"\1aws_az.", name)

    provider = get_provider_for_resource(name)
    if provider == "unknown":
        return _unknown_provider_label(name, show_title)
    return _provider_label(name, provider, show_title, is_group)


def node_label(name: str, tfdata: Dict[str, Any], is_group: bool = False) -> str:
    """The label drawn for a node or the caption of a box.

    A ``label`` set by an annotation ``update`` (or render_graph
    ``attributes``) wins over every other label mode, --use-tf-names and
    --use-resource-names included. A node card's label is wrapped to fit the
    card like any other; a box caption is used as written. Otherwise this is
    :func:`pretty_name`.
    """
    custom = _annotated_attribute(name, "label", tfdata)
    if isinstance(custom, (str, int, float)) and not isinstance(custom, bool):
        text = str(custom).strip()
        if text:
            if is_group:
                return dot_text(text)
            return dot_text(
                _fit_to_card(text, provider=get_provider_for_resource(name))
            )
    return dot_text(pretty_name(name, is_group=is_group))


_IMAGE_ROOT = Path(__file__).resolve().parents[1] / "resource_images"


# Flow step badges TerraVision draws (drawing._badge_image), by their
# generated names only
_BADGE_DIR = Path(tempfile.gettempdir()) / "terravision-badges"
_BADGE_NAME = re.compile(r"^badge-[0-9a-f]{16}\.png$")


def is_bundled_image(path: str) -> bool:
    """Whether ``path`` is an image TerraVision itself provides.

    SVG, HTML and draw.io output embed the images a diagram references, so
    the files stay self-contained. Only TerraVision's own images may be
    read for that: its icons, and the flow step badges it generates. A link
    added through a label could otherwise name any file the user can read,
    and its content would be copied into the output.
    """
    try:
        resolved = Path(path).resolve()
    except (OSError, ValueError):
        return False
    if not resolved.is_file():
        return False
    if resolved.is_relative_to(_IMAGE_ROOT):
        return True
    return resolved.parent == _BADGE_DIR.resolve() and bool(
        _BADGE_NAME.match(resolved.name)
    )


def _renamed_types() -> Dict[str, str]:
    from modules.config.renamed_types import RENAMED_TYPES

    return RENAMED_TYPES


_TYPE_AT = re.compile(r"(^|\.)([a-z][a-z0-9_]*)(\.)")


def _rename_type(node: str, mapping: Dict[str, str]) -> str:
    """``node`` with its resource type renamed by ``mapping``, if listed.

    The type is the part after any module path: module.x.aws_nlb.web~1. An
    annotation's wildcard may be the type alone: aws_nlb*.
    """
    if not isinstance(node, str):
        return node
    if node.endswith("*") and node[:-1] in mapping:
        return mapping[node[:-1]] + "*"
    plain = get_no_module_name(node)
    if not plain or "." not in plain:
        return node
    kind = plain.split(".", 1)[0]
    if kind not in mapping:
        return node
    prefix = node[: len(node) - len(plain)]
    return prefix + mapping[kind] + plain[len(kind) :]


def public_name(node: str) -> str:
    """The name a graph written by TerraVision uses: tv_ for invented types."""
    return _rename_type(node, _renamed_types())


def public_text(message: str) -> str:
    """A message with the nodes it mentions under their public names."""
    return re.sub(
        r"(?<![\w])[a-z][a-z0-9_]*(?=\.)",
        lambda kind: _renamed_types().get(kind.group(), kind.group()),
        message,
    )


def internal_name(node: str) -> str:
    """The pipeline's name for a node a graph names with a tv_ type."""
    from modules.config.renamed_types import RENAMED_NODES

    if isinstance(node, str) and node in RENAMED_NODES:
        return RENAMED_NODES[node]
    return _rename_type(node, {v: k for k, v in _renamed_types().items()})


def rename_nodes(value: Any, rename) -> Any:
    """``value`` with every node name in it renamed, keys and strings alike."""
    if isinstance(value, dict):
        return {
            rename_nodes(k, rename): rename_nodes(v, rename) for k, v in value.items()
        }
    if isinstance(value, list):
        return [rename_nodes(v, rename) for v in value]
    if isinstance(value, str):
        # A flow step or edge label names an arrow as "A -> B"
        if " -> " in value:
            return " -> ".join(rename(part) for part in value.split(" -> "))
        return rename(value)
    return value


def load_hcl(handle) -> Dict[str, Any]:
    """Parse HCL with python-hcl2, in the shape TerraVision reads.

    python-hcl2 8 keeps string quotes, marks blocks and keeps comments by
    default; these options give the 4.x shape (issue #271). One difference
    remains: an expression holding an object, such as jsonencode({...}),
    comes back as its HCL text rather than a Python-style dict.
    """
    import hcl2

    options = hcl2.SerializationOptions(
        strip_string_quotes=True,
        explicit_blocks=False,
        with_comments=False,
        preserve_heredocs=False,
    )
    return hcl2.load(handle, serialization_options=options)


SIMPLIFY_TIP_OVER = 60


def drawn_resource_count(tfdata: Dict[str, Any]) -> int:
    """Resources the diagram draws as icons: not boxes, not hidden types."""
    from modules.config_loader import load_config
    from modules.provider_detector import get_primary_provider_or_default

    provider = get_primary_provider_or_default(tfdata)
    config = load_config(provider)
    skip = set(getattr(config, f"{provider.upper()}_GROUP_NODES", [])) | set(
        tfdata.get("hidden") or getattr(config, f"{provider.upper()}_HIDE_NODES", [])
    )
    graph = tfdata.get("graphdict") or {}
    nodes = set(graph) | {n for links in graph.values() for n in links}
    return sum(1 for n in nodes if get_no_module_name(n).split(".")[0] not in skip)


def simplify_tip(tfdata: Dict[str, Any]) -> str:
    """A suggestion to try --simplified, for a diagram too big to read, or ""."""
    count = drawn_resource_count(tfdata)
    if count <= SIMPLIFY_TIP_OVER:
        return ""
    return (
        f"This diagram draws {count} resources. For an overview that leaves out "
        "networking and IAM detail, draw it again with --simplified."
    )


def dot_text(text: str) -> str:
    """Text from an annotation or the plan, made safe to place in a label.

    Labels go into Graphviz HTML tables, and a plain label that starts with
    < and ends with > is written unquoted, as HTML. Unescaped, a label could
    close the table and add attributes of its own, such as a link. Graphviz
    shows &amp; &lt; &gt; as the characters in plain labels too.
    """
    return html.escape(str(text), quote=False)


def replace_variables(
    vartext: str,
    filename: Union[str, List[str]],
    all_variables: Dict[str, Any],
    quotes: bool = False,
) -> Optional[str]:
    """Replace Terraform variable references with actual values.

    Args:
        vartext: Text containing variable references
        filename: Source filename for error messages
        all_variables: Dictionary of variable values
        quotes: Whether to add quotes (unused)

    Returns:
        Text with variables replaced
    """
    # Replace Variables found within resource meta data
    # Replace Variables found within resource meta data
    if isinstance(filename, list):
        filename = filename[0]
    vartext = str(vartext).strip()
    replaced_vartext = vartext
    var_found_list = re.findall(r"var\.[A-Za-z0-9_-]+", vartext)
    if var_found_list:
        for varstring in var_found_list:
            varname = varstring.replace("var.", "")
            with suppress(Exception):
                if str(all_variables[varname]) == "":
                    replaced_vartext = replaced_vartext.replace(varstring, '""')
                else:
                    replacement_value = getvar(varname, all_variables)
                    if replacement_value == "NOTFOUND":
                        click.echo(
                            click.style(
                                f"\nERROR: No variable value supplied for var.{varname} in {os.path.basename(os.path.dirname(filename))}/{os.path.basename(filename)}",
                                fg="red",
                                bold=True,
                            )
                        )
                        click.echo(
                            "Consider passing a valid Terraform .tfvars variable file with the --varfile parameter or setting a TF_VAR env variable\n"
                        )
                        exit(1)
                    replaced_vartext = replaced_vartext.replace(
                        "${" + varstring + "}", str(replacement_value)
                    )
                    replaced_vartext = replaced_vartext.replace(
                        varstring, str(replacement_value)
                    )
        return replaced_vartext


def _log_item(fname: str, item: Any) -> None:
    """Print one parsed item beside the file it came from."""
    click.echo(f"    {fname}: {item}".replace(";", "|"))


def _log_parsed_items(file: str, valuelist: List[Any]) -> None:
    """Print what one file holds of a section, a line per item."""
    filepath = Path(file)
    fname = filepath.parent.name + "/" + filepath.name
    for item in valuelist:
        if isinstance(item, dict):
            for key in item:
                _log_item(fname, f"{key}.{next(iter(item[key]))}")
        else:
            _log_item(fname, item)


def _log_module_variables(module: str, variable: Dict[str, Any]) -> None:
    """Print a module's variables, with long values cut short."""
    if module == "main":
        variable["source"] = "main"
    click.echo(f"\n    Module: {module}")
    for key in variable:
        if key.startswith("source"):
            continue
        showval = str(variable[key])
        if len(showval) > 60:
            showval = showval[:60] + "..."
        click.echo(f"      var.{key} = {showval}")


def output_log(tfdata: Dict[str, Any]) -> None:
    """Output parsed Terraform data to console.

    Args:
        tfdata: Terraform data dictionary
    """
    for section in output_sections:
        click.echo(f"\n  {section.title()} list :")
        for file, valuelist in (tfdata.get("all_" + section) or {}).items():
            _log_parsed_items(file, valuelist)
    if tfdata.get("variable_map"):
        click.echo("\n  Variable List:")
        for module, variable in tfdata["variable_map"].items():
            _log_module_variables(module, variable)


def getvar(variable_name, all_variables_dict):
    """Retrieve a Terraform variable value from environment or variables dictionary.

    Searches for variable values in the following order:
    1. Environment variable with TF_VAR_ prefix
    2. Exact match in all_variables_dict
    3. Case-insensitive match in all_variables_dict

    Args:
        variable_name: Name of the variable to retrieve (without 'var.' prefix)
        all_variables_dict: Dictionary containing all defined Terraform variables

    Returns:
        str: Variable value if found, "NOTFOUND" otherwise
    """
    # See if variable exists as an environment variable
    env_var = os.getenv("TF_VAR_" + variable_name)
    if env_var:
        return env_var

    # Check if it exists in all variables dict
    if variable_name in all_variables_dict:
        return all_variables_dict[variable_name]

    # Check if same variable with different casing exists
    for var in all_variables_dict:
        if var.lower() == variable_name.lower():
            return all_variables_dict[var]

    return "NOTFOUND"


def find_common_elements(dict_of_lists: dict, keyword: str) -> list:
    """Find shared elements between dictionary lists where keys contain a keyword.

    Identifies elements that appear in multiple lists, but only when both keys
    contain the specified keyword. Useful for finding duplicate connections
    between similar resources (e.g., security groups).

    Args:
        dict_of_lists: Dictionary where values are lists of elements
        keyword: String that must be present in both keys to check for common elements

    Returns:
        list: List of tuples (key1, key2, common_element) for each shared element
    """
    matching = [(key, items) for key, items in dict_of_lists.items() if keyword in key]
    results = []
    for key1, list1 in matching:
        for key2, list2 in matching:
            # Skip comparing a key with itself
            if key1 != key2:
                results.extend((key1, key2, item) for item in list1 if item in list2)
    return results


def find_shared_security_groups(graphdict: dict) -> list:
    """Find all keys where the same security group appears in multiple connection lists"""
    sg_to_keys = {}

    # Build mapping of security groups to keys that reference them
    for key, connections in graphdict.items():
        for connection in connections:
            if "aws_security_group" in connection:
                if connection not in sg_to_keys:
                    sg_to_keys[connection] = []
                sg_to_keys[connection].append(key)

    # Return keys where security groups are shared (appear in multiple lists)
    return [key for sg, keys in sg_to_keys.items() if len(keys) > 1 for key in keys]


def find_resource_references(
    searchdict: Dict[str, List[str]], target_resource: str
) -> Dict[str, List[str]]:
    """Find all dictionary entries that reference a target resource.

    Args:
        searchdict: Dictionary to search
        target_resource: Resource name to find

    Returns:
        Dictionary of entries containing the target resource
    """
    final_dict = dict()
    for item in searchdict:
        if target_resource in searchdict[item]:
            final_dict[item] = searchdict[item]
        for listitem in searchdict[item]:
            if target_resource in listitem:
                final_dict[item] = searchdict[item]
    return final_dict


def find_resource_containing(search_list: List[str], keyword: str) -> Union[str, bool]:
    """Find first resource in list containing keyword.

    Args:
        search_list: List of resource names
        keyword: Keyword to search for

    Returns:
        First matching resource name or False
    """
    for actual_name in search_list:
        if keyword in actual_name:
            found = actual_name
            return found
    return False


def find_all_resources_containing(
    search_list: List[str], keyword: str
) -> Union[List[str], bool]:
    """Find all resources in list containing keyword.

    Args:
        search_list: List of resource names
        keyword: Keyword to search for

    Returns:
        List of matching resource names or False
    """
    foundlist = list()
    for actual_name in search_list:
        if keyword in actual_name:
            foundlist.append(actual_name)
    if foundlist:
        return foundlist
    else:
        return False


def append_dictlist(thelist: List[Any], new_item: Any) -> List[Any]:
    """Append item to list and return new list.

    Checks for duplicates before appending to prevent duplicate connections.

    Args:
        thelist: Original list
        new_item: Item to append

    Returns:
        New list with item appended (no duplicates)
    """
    new_list = list(thelist)
    if new_item not in new_list:
        new_list.append(new_item)
    return new_list


def remove_recursive(graphdict: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """Debug function to print recursive references.

    Args:
        graphdict: Graph dictionary

    Returns:
        Unchanged graph dictionary
    """
    for node, connections in graphdict.items():
        if node in connections:
            print(node)
        for c in connections:
            if graphdict.get(c):
                if node in graphdict.get(c):
                    print(node, c)
    return graphdict


def _without_unset(value: Any) -> Any:
    """Strip attributes Terraform left unset, recursively.

    check_variant() does a substring search over the stringified metadata, so
    it hits attribute *names* as readily as values. "compute_config": []
    means EKS auto mode is switched off, yet the bare name was enough to
    rename the cluster to its auto variant. An attribute with no value
    carries no signal, so it should not be in the haystack at all.

    The same goes for True, the plan's "known after apply" marker. AWS
    provider 6.x computes compute_config, so a cluster without auto mode
    plans it as True and the name alone matched again. No keyword matches
    the text "True", so dropping a real boolean loses nothing either.
    (`is True`, because 1 == True would drop a count of 1 too.)
    """
    if isinstance(value, dict):
        return {
            k: _without_unset(v)
            for k, v in value.items()
            if v is not True and v not in (None, "", [], {}, ())
        }
    if isinstance(value, list):
        return [_without_unset(v) for v in value]
    return value


def _variant_by_attribute(
    variants: Dict[str, Any], metadata: Dict[str, Any]
) -> Union[str, bool]:
    """The variant one attribute names (load_balancer_type = "gateway")."""
    value = _attribute_value(metadata, variants["attribute"])
    # Unset, or known only after apply: Terraform's default kind
    value = value or variants.get("default", "")
    return variants["values"].get(value, False)


def _variant_by_keyword(variants: Dict[str, str], haystack: str) -> Union[str, bool]:
    """The variant of the first keyword found in the stringified metadata."""
    for keyword, variant in variants.items():
        if keyword in haystack:
            return variant
    return False


def check_variant(
    resource: str, metadata: Dict[str, Any], tfdata: Dict[str, Any]
) -> Union[str, bool]:
    """Check if resource has a variant suffix based on metadata.

    Args:
        resource: Resource name
        metadata: Resource metadata
        tfdata: Terraform data dictionary (required for provider-specific config)

    Returns:
        Variant name or False

    Note:
        This function now REQUIRES tfdata to load provider-specific NODE_VARIANTS.
        It no longer uses module-level defaults.
    """
    # Load provider-specific constants
    config_constants = _get_provider_config_constants(tfdata)
    NODE_VARIANTS = config_constants["NODE_VARIANTS"]

    resource_type = get_no_module_name(resource).split(".")[0]
    haystack = str(_without_unset(metadata))
    for variant_service, variants in NODE_VARIANTS.items():
        if "attribute" in variants:
            # The precise form: one attribute says which kind it is, so read
            # just that, and only for this exact type, not every type that
            # starts with its name
            if resource_type == variant_service:
                return _variant_by_attribute(variants, metadata)
        elif resource.startswith(variant_service):
            return _variant_by_keyword(variants, haystack)
    return False


def _attribute_value(metadata: Dict[str, Any], attribute: str) -> str:
    """An attribute's value, lowercased, from the plan view, then the HCL one.

    handle_variants() passes {"plan": {...}, "hcl": {...}}; other callers pass
    one metadata dict. "Known after apply" (True), unset values and
    unresolved expressions (``${var.load_balancer_type}``) give "".
    """
    if not isinstance(metadata, dict):
        return ""
    views = [metadata.get("plan"), metadata.get("hcl"), metadata]
    for view in views:
        if isinstance(view, dict):
            value = view.get(attribute)
            if isinstance(value, str) and "${" not in value:
                # The HCL view can keep the quotes: '"application" '
                value = value.strip().strip("\"'").strip().lower()
                if value:
                    return value
    return ""


def find_replace(find: str, replace: str, string: str) -> str:
    """Replace first occurrence of substring.

    Args:
        find: Substring to find
        replace: Replacement string
        string: Source string

    Returns:
        Modified string
    """
    original_string = string
    string = string.replace(find, replace, 1)
    return string


def list_of_parent_nodes(
    graphdict: Dict[str, List[str]], nodelist: List[str]
) -> List[str]:
    """Get list of parent nodes for given node list.

    Args:
        graphdict: Graph dictionary
        nodelist: List of nodes to find parents for

    Returns:
        List of parent node names without numbered suffixes
    """
    parent_list = list()
    for node in nodelist:
        parent_nodes = list_of_parents(graphdict, node)
        for p in parent_nodes:
            if "~" not in p:
                parent_list.append(p)
    return parent_list


def is_or_copies(node: str, resource: str) -> bool:
    """Whether a node is a resource or one of its copies.

    ``web`` has the copies ``web~1`` and ``web["a"]``; ``web_b`` is another
    resource (issue #388).
    """
    return node == resource or node.startswith((f"{resource}~", f"{resource}["))


def has_name(text: str, name: str) -> bool:
    """Whether a text has a resource's name in it, and not just a longer one.

    "aws_subnet.a" is in "${aws_subnet.a.id}", and not in "aws_subnet.a_private".
    """
    return name in text and bool(re.search(re.escape(name) + r"(?![\w-])", text))


def _names_target(item: Any, target: str, exactmatch: bool) -> bool:
    """Whether a connection is *target* or, without exactmatch, a copy of it.

    A target that ends at a dot is a type: every resource of it matches.
    """
    item_name = get_no_module_name(item)
    target_name = get_no_module_name(target)
    if exactmatch:
        return item_name == target_name
    if target_name.endswith("."):
        return item_name.startswith(target_name)
    return is_or_copies(item_name, target_name)


def list_of_parents(
    searchdict: Dict[str, List[str]], target: str, exactmatch: bool = False
) -> List[str]:
    """Nodes that list the target, or a copy of it, among their connections.

    Args:
        searchdict: Graph dictionary
        target: Node to find, or every node of a type: "aws_subnet.*"
        exactmatch: Leave out the target's numbered and keyed copies

    Returns:
        List of nodes that link to or hold the target
    """
    wanted = target.replace("*", "") if ".*" in target else target
    return [
        node
        for node, connections in searchdict.items()
        if target in connections
        or any(c and _names_target(c, wanted, exactmatch) for c in connections)
    ]


def any_parent_has_count(tfdata: Dict[str, Any], target_resource: str) -> bool:
    """Check if any parent resource has count/for_each attribute.

    Args:
        tfdata: Terraform data dictionary
        target_resource: Resource to check parents for

    Returns:
        True if any parent has count attribute
    """
    parents_list = list_of_parents(tfdata["graphdict"], target_resource)
    any_parent_has_count = False
    # Check if any of the parents of the connections have a count property
    for parent in parents_list:
        if "~" in parent:
            any_parent_has_count = True
            break
        c = (
            tfdata["meta_data"][parent].get("count")
            or tfdata["meta_data"][parent].get("for_each")
            or tfdata["meta_data"][parent].get("desired_count")
            or tfdata["meta_data"][parent].get("max_capacity")
        )
        if tfdata["meta_data"].get(parent) and isinstance(c, int):
            any_parent_has_count = True
    return any_parent_has_count


def consolidated_node_check(
    resource_type: str, tfdata: Dict[str, Any]
) -> Union[str, bool]:
    """Check if resource should be consolidated into a standard node.

    Args:
        resource_type: Resource type to check
        tfdata: Terraform data dictionary (required for provider-specific config)

    Returns:
        Consolidated node name or False

    Note:
        This function now REQUIRES tfdata to load provider-specific CONSOLIDATED_NODES.
        It no longer uses module-level defaults.
    """
    # Load provider-specific constants
    config_constants = _get_provider_config_constants(tfdata)
    CONSOLIDATED_NODES = config_constants["CONSOLIDATED_NODES"]

    for checknode in CONSOLIDATED_NODES:
        prefix = str(list(checknode.keys())[0])
        if get_no_module_name(resource_type).startswith(prefix) and resource_type:
            return checknode[prefix]["resource_name"]
    return False


def remove_all_items(test_list: List[str], item: str) -> List[str]:
    """Remove all occurrences of item from list.

    Args:
        test_list: List to filter
        item: Item to remove

    Returns:
        Filtered list
    """
    # using filter() + __ne__ to perform the task
    # using filter() + __ne__ to perform the task
    res = list(filter((item).__ne__, test_list))
    return res


def list_of_dictkeys_containing(
    searchdict: Dict[str, Any], target_keyword: str
) -> List[str]:
    """Find all dictionary keys containing a keyword.

    Args:
        searchdict: Dictionary to search
        target_keyword: Keyword to find in keys

    Returns:
        List of matching keys
    """
    final_list = list()
    for item in searchdict:
        if target_keyword in item:
            final_list.append(item)
    return final_list


def cleanup_curlies(text: str) -> str:
    """Remove curly braces and dollar signs from text.

    Args:
        text: Text to clean

    Returns:
        Cleaned text
    """
    text = str(text)
    for ch in ["$", "{", "}"]:
        if ch in text:
            text = text.replace(ch, "")
    return text.strip()


def strip_var_curlies(s: str) -> str:
    """Remove Terraform variable syntax ${} from string.

    Args:
        s: String with variable syntax

    Returns:
        String with variable syntax removed
    """
    final_string = ""
    stack = []
    if ".id}" in s:
        s = s.replace(".id}", "}")
    if "${" in s:
        s = s.replace("${", "~")
    for i in range(len(s)):
        if s[i] == "~":
            stack.append(s[i])
        elif s[i] == "{":
            stack.append(s[i])
            final_string += s[i]
        elif stack and stack[-1] == "~" and s[i] == "}":
            stack.pop()
            final_string += " "
        elif stack and stack[-1] == "{" and s[i] == "}":
            stack.pop()
            final_string += s[i]
        else:
            final_string += s[i]
    return final_string


def cleanup(text: str) -> str:
    """Remove special characters from text.

    Args:
        text: Text to clean

    Returns:
        Cleaned text
    """
    text = str(text)
    for ch in [
        "\\",
        "`",
        "*",
        "{",
        "}",
        "(",
        ")",
        ">",
        "!",
        "$",
        "'",
        '"',
        "  ",
        ",",
        "[",
    ]:
        if ch in text:
            text = text.replace(ch, " ")
    return text.strip()


def extract_terraform_resource(text: str) -> List[str]:
    """Extract Terraform resource references from string.

    Args:
        text: Text containing resource references

    Returns:
        List of resource references found
    """
    import re

    results = []

    # Pattern for aws_resource.name (with or without quotes/spaces)
    aws_pattern = r"(aws_\w+\.\w[\w-]*)"
    aws_matches = re.findall(aws_pattern, text)
    results.extend(aws_matches)

    # Pattern for Azure resources (azurerm_, azuread_, azapi_)
    azure_pattern = r"((?:azurerm|azuread|azapi)_\w+\.\w[\w-]*)"
    azure_matches = re.findall(azure_pattern, text)
    results.extend(azure_matches)

    # Pattern for GCP resources
    gcp_pattern = r"(google_\w+\.\w[\w-]*)"
    gcp_matches = re.findall(gcp_pattern, text)
    results.extend(gcp_matches)

    # Pattern for module.name.resource.name[*].id
    module_pattern = r"module\.(\w[\w-]*)\.(\w+_\w+)\.(\w[\w-]*)(?:\[\*?\])?(?:\.id)?"
    module_matches = re.findall(module_pattern, text)
    for match in module_matches:
        results.append(f"module.{match[0]}.{match[1]}.{match[2]}")

    return results


def remove_terraform_functions(text: str) -> str:
    """Remove Terraform functions from ${} expressions.

    Keeps only the inner content of function calls.

    Args:
        text: Text with Terraform function calls

    Returns:
        Text with functions removed
    """
    pattern = r"\$\{([^}]+)\}"

    def process_expression(match):
        content = match.group(1)
        # Common Terraform functions to remove
        functions = [
            "try",
            "coalesce",
            "lookup",
            "element",
            "length",
            "join",
            "split",
            "format",
            "formatlist",
        ]

        for func in functions:
            func_pattern = rf"{func}\s*\(\s*([^,)]+)(?:\s*,\s*[^)]+)?\s*\)"
            func_match = re.search(func_pattern, content)
            if func_match:
                return func_match.group(1)

        return content

    return re.sub(pattern, process_expression, text)


# Resources that are INTENTIONALLY shared across groups (cross-group by design)
_SHARED_BY_DESIGN = (
    "_subnet_group",  # aws_elasticache_subnet_group, aws_db_subnet_group, etc.
    "_route_table_association",  # Route table associations
    "_nat_gateway",  # NAT gateways can be shared
    "_internet_gateway",  # Internet gateways span VPC
    "_route_table",  # Route tables can be shared
)

# Resources that are typically non-drawable (no icon/not visually rendered)
_NON_DRAWABLE = (
    "aws_appautoscaling_policy",
    "aws_appautoscaling_target",
    "aws_iam_role_policy_attachment",
    "aws_iam_policy",
    "aws_cloudwatch_metric_alarm",
    "aws_route_table_association",
)


def _may_be_shared(connection: str, group_types: List[str]) -> bool:
    """Whether several groups may point at *connection* without a problem."""
    if connection.startswith(("tv_", "aws_group.")):
        return True
    return any(
        part in connection
        for part in (*group_types, *_SHARED_BY_DESIGN, *_NON_DRAWABLE)
    )


def validate_no_shared_connections(
    graphdict: Dict[str, List[str]], tfdata: Dict[str, Any]
) -> Tuple[bool, List[str]]:
    """Validate that no two group nodes share connections to the same resource.

    This is critical for graphviz rendering. When multiple groups (subnets, AZs, etc.)
    point to the same resource, it creates rendering issues. Resources should be
    expanded into numbered instances (~1, ~2, etc.) to match their parent groups.

    However, some resources are INTENTIONALLY shared across groups:
    - Subnet groups (ElastiCache, RDS) - span multiple subnets by design
    - Route table associations - connect route tables to subnets
    - Non-drawable resources (no icon) - don't appear in visual diagram

    Args:
        graphdict: Graph dictionary mapping nodes to their connections
        tfdata: Terraform data dictionary with provider config

    Returns:
        Tuple of (is_valid, list_of_errors)
        - is_valid: True if no shared connections found, False otherwise
        - list_of_errors: List of error messages describing violations

    Example violations:
        - aws_subnet.a → aws_instance.web
        - aws_subnet.b → aws_instance.web
        Result: ERROR - aws_instance.web should be aws_instance.web~1, aws_instance.web~2
    """
    config = _get_provider_config_constants(tfdata)
    GROUP_NODES = config.get("GROUP_NODES", [])

    # Build mapping of resource → list of parent groups
    resource_to_parents: Dict[str, List[str]] = {}
    for node, connections in graphdict.items():
        if not any(group_type in node for group_type in GROUP_NODES):
            continue
        for connection in connections:
            if not _may_be_shared(connection, GROUP_NODES):
                resource_to_parents.setdefault(connection, []).append(node)

    # Check for violations: any resource with multiple parent groups that is
    # not already a numbered instance (ends with ~N)
    errors = [
        f"SHARED CONNECTION VIOLATION: '{resource}' is connected from multiple groups: {parent_groups}. "
        f"This causes graphviz rendering issues. Resource should be expanded into numbered instances "
        f"({resource}~1, {resource}~2, etc.) to match each parent group."
        for resource, parent_groups in resource_to_parents.items()
        if len(parent_groups) > 1 and "~" not in resource
    ]

    return (len(errors) == 0, errors)


def validate_graphdict(
    graphdict: Dict[str, List[str]], tfdata: Dict[str, Any]
) -> Tuple[bool, List[str]]:
    """Run all validation checks on graphdict before rendering.

    This function aggregates all validation checks to catch common issues
    that cause rendering problems or incorrect diagrams.

    Args:
        graphdict: Graph dictionary mapping nodes to their connections
        tfdata: Terraform data dictionary

    Returns:
        Tuple of (is_valid, list_of_all_errors)
    """
    all_errors = []

    # Check 1: No shared connections between groups
    valid, errors = validate_no_shared_connections(graphdict, tfdata)
    if not valid:
        all_errors.extend(errors)

    # Future checks can be added here:
    # - Check for circular dependencies
    # - Check for orphaned nodes
    # - Check for invalid node names
    # - etc.

    return (len(all_errors) == 0, all_errors)


def delete_node(
    tfdata: Dict[str, Any],
    node_name: str,
    remove_from_connections: bool = True,
    delete_meta_data: bool = False,
) -> None:
    """Remove a node from graphdict and optionally from meta_data.

    Args:
        tfdata: Terraform data dictionary containing 'graphdict' and 'meta_data'
        node_name: The node to delete
        remove_from_connections: If True, also remove node_name from all
            connection lists in graphdict. Set to False when the caller
            handles connection cleanup separately.
        delete_meta_data: If True, also remove from meta_data. Defaults to
            False because later pipeline stages often need meta_data for
            nodes that have been removed from graphdict.
    """
    tfdata["graphdict"].pop(node_name, None)
    if delete_meta_data:
        tfdata["meta_data"].pop(node_name, None)
    if remove_from_connections:
        for connections in tfdata["graphdict"].values():
            if isinstance(connections, list) and node_name in connections:
                connections.remove(node_name)


def rename_node(
    tfdata: Dict[str, Any],
    old_name: str,
    new_name: str,
    update_connections: bool = True,
    rename_meta_data: bool = False,
) -> None:
    """Rename a node in graphdict and optionally meta_data.

    Args:
        tfdata: Terraform data dictionary
        old_name: Current node name
        new_name: Desired new node name
        update_connections: If True, replace old_name with new_name in all
            connection lists using in-place index replacement to preserve ordering.
        rename_meta_data: If True, also move meta_data from old_name to new_name.
            Defaults to False because many callers only rename the graphdict key
            while later pipeline stages still need meta_data at the old key.
    """
    if old_name not in tfdata["graphdict"]:
        return
    tfdata["graphdict"][new_name] = tfdata["graphdict"].pop(old_name)
    if rename_meta_data and old_name in tfdata["meta_data"]:
        tfdata["meta_data"][new_name] = tfdata["meta_data"].pop(old_name)
    if update_connections:
        for connections in tfdata["graphdict"].values():
            if isinstance(connections, list) and old_name in connections:
                idx = connections.index(old_name)
                connections[idx] = new_name


def safe_remove_connection(
    tfdata: Dict[str, Any],
    parent_node: str,
    child_node: str,
) -> bool:
    """Safely remove child_node from parent_node's connection list.

    Args:
        tfdata: Terraform data dictionary
        parent_node: The node whose connection list to modify
        child_node: The node to remove from parent_node's connections

    Returns:
        True if the connection was found and removed, False otherwise.
    """
    connections = tfdata["graphdict"].get(parent_node)
    if connections is not None and child_node in connections:
        connections.remove(child_node)
        return True
    return False


def _get_os_family() -> str:
    """Detect the operating system family for install instructions."""
    system = platform.system()
    if system == "Darwin":
        return "macos"
    elif system == "Linux":
        if is_wsl():
            return "wsl"
        try:
            with open("/etc/os-release") as f:
                content = f.read().lower()
                if "ubuntu" in content or "debian" in content:
                    return "debian"
        except OSError:
            pass
        return "linux"
    elif system == "Windows":
        return "windows"
    return "unknown"


# Resolved Terraform-compatible binary: 'terraform' or 'tofu' (OpenTofu).
# Set by the CLI --engine flag via set_tf_binary(); defaults to autodetection.
_TF_BINARY: Optional[str] = None


def set_tf_binary(engine: str = "auto") -> str:
    """Resolve and store the Terraform-compatible binary to use.

    Terraform and OpenTofu share an identical CLI for the subcommands
    Terravision relies on (init, workspace, plan, show -json, graph), so the
    only difference is the executable name.

    Args:
        engine: 'terraform', 'tofu', or 'auto'. With 'auto' we prefer
            'terraform' when present on PATH and fall back to 'tofu'.

    Returns:
        The resolved binary name.
    """
    global _TF_BINARY
    engine = (engine or "auto").lower()
    if engine in ("terraform", "tofu"):
        _TF_BINARY = engine
    elif shutil.which("terraform"):
        _TF_BINARY = "terraform"
    elif shutil.which("tofu"):
        _TF_BINARY = "tofu"
    else:
        # Neither found: keep 'terraform' so check_dependencies reports the
        # missing-executable error against the default name.
        _TF_BINARY = "terraform"
    return _TF_BINARY


def get_tf_binary() -> str:
    """Return the resolved Terraform-compatible binary, autodetecting if unset."""
    if _TF_BINARY is None:
        return set_tf_binary("auto")
    return _TF_BINARY


# install commands are looked up by OS family, falling back to "default".
# Ubuntu 26.04+ and Debian testing ship Graphviz's layout engines as separate
# packages, and `graphviz` does not pull in the neato one that TerraVision
# renders with.
NEATO_PLUGIN_HINT = (
    "# Ubuntu 26.04+ / Debian testing also: sudo apt install libgvplugin-neato-layout8"
)

# Lines starting with "#" are printed verbatim as guidance/doc links.
# The terraform entry's executable is resolved at call time via
# get_tf_binary(), so it follows the --engine flag (terraform or tofu).
DEPENDENCIES: Dict[str, Dict[str, Any]] = {
    "graphviz": {
        "name": "Graphviz",
        "executables": ["dot", "neato", "gvpr"],
        "install": {
            "macos": ["brew install graphviz"],
            "debian": [
                "sudo apt update",
                "sudo apt install graphviz",
                NEATO_PLUGIN_HINT,
            ],
            "wsl": [
                "sudo apt update",
                "sudo apt install graphviz",
                NEATO_PLUGIN_HINT,
            ],
            "windows": [
                "winget install --id Graphviz.Graphviz -e",
                "# or: scoop install graphviz",
                "# or: choco install graphviz",
            ],
            "default": [
                "# Install Graphviz using your package manager:",
                "#   sudo apt install graphviz   (Debian/Ubuntu)",
                "#   sudo dnf install graphviz    (Fedora/RHEL)",
                "# Or download from: https://graphviz.org/download/",
            ],
        },
    },
    "git": {
        "name": "Git",
        "executables": ["git"],
        "install": {
            "macos": ["brew install git"],
            "debian": ["sudo apt update", "sudo apt install git"],
            "wsl": ["sudo apt update", "sudo apt install git"],
            "windows": ["winget install --id Git.Git -e   # or: scoop install git"],
            "default": ["# Install Git: https://git-scm.com/download"],
        },
    },
    "terraform": {
        "name": "Terraform",
        "executables": [],
        "install": {
            "macos": [
                "brew tap hashicorp/tap",
                "brew install hashicorp/terraform",
            ],
            "default": [
                "# Install Terraform: https://developer.hashicorp.com/terraform/install"
            ],
        },
    },
}


def is_graph_json_source(source: str) -> bool:
    """Return True when ``source`` is a pre-built graph (or tfdata) JSON file.

    Such sources are loaded directly and never run Terraform. This is the one
    place that decides it, so preflight and compilation cannot disagree.
    TerraVision Graph files use the ``.tvg.json`` extension, which this also
    matches; the check is case-insensitive.
    """
    return source.lower().endswith(".json")


def needs_terraform(source: str, planfile: str = "") -> bool:
    """Whether a run will call Terraform (or OpenTofu), so it must be installed.

    A graph or tfdata JSON source is loaded directly, and a pre-generated
    plan (--planfile with --graphfile) is read from its files (issue #268).
    """
    return not (is_graph_json_source(source) or planfile)


def is_graph_file_source(source: str) -> bool:
    """Return True when ``source`` is a plain graph file rather than a replay.

    Both are JSON. A tfdata.json replay (written by ``--debug``, whatever it
    is called) carries the Terraform data under ``all_resource``; a graph
    file (``.tvg.json``) holds only nodes and connections. This is the same
    test the loader uses. An unreadable file counts as neither, so the
    normal loading errors still report it.
    """
    if not is_graph_json_source(source):
        return False
    try:
        with open(source, "r") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and "all_resource" not in data


# Why visualise refuses graph files, shared by the CLI and the MCP server.
VISUALISE_GRAPH_FILE_ERROR = (
    "visualise shows the Terraform attributes behind each resource, and a graph "
    "file (.tvg.json) has none. For a graph file, use `terravision draw --format "
    "svg`: the SVG opens in any browser and embeds in HTML pages. Or run "
    "visualise on Terraform code or a tfdata.json replay (from --debug)."
)


# Folders added to this process's PATH because a tool was installed but not on
# PATH, as (tool, folder); the dependency check reports them.
TOOL_DIRS_ADDED: List[Tuple[str, str]] = []


def _append_tool_dir(directory: str, tool: str) -> None:
    os.environ["PATH"] = os.pathsep.join(
        p for p in (os.environ.get("PATH", ""), directory) if p
    )
    TOOL_DIRS_ADDED.append((tool, directory))


def _graphviz_install_dirs() -> List[Path]:
    """Standard Graphviz locations that may be missing from PATH.

    Windows: the Graphviz installer only adds itself to PATH when asked, and a
    silent install such as ``winget install Graphviz.Graphviz`` never asks.
    macOS: apps started from the Dock or Finder, such as Claude Desktop and
    the MCP servers it launches, get a minimal PATH without Homebrew
    (``/opt/homebrew/bin`` on Apple silicon, ``/usr/local/bin`` on Intel) or
    MacPorts (``/opt/local/bin``).
    """
    system = platform.system()
    if system == "Windows":
        return [
            Path(os.environ[base]) / "Graphviz" / "bin"
            for base in ("ProgramFiles", "ProgramFiles(x86)")
            if os.environ.get(base)
        ]
    if system == "Darwin":
        return [
            Path(p) for p in ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin")
        ]
    return []


def add_graphviz_to_path() -> Optional[str]:
    """Use a standard Graphviz install that is not on PATH.

    When ``dot`` is not on PATH but sits in one of the standard locations
    above, append that directory to this process's PATH, which the graphviz
    library and the ``gvpr`` calls inherit. The user's PATH is not changed,
    and an existing ``dot`` on PATH always wins.

    Returns:
        The directory added to PATH, or None when nothing was changed.
    """
    if shutil.which("dot"):
        return None
    exe = "dot.exe" if platform.system() == "Windows" else "dot"
    for bin_dir in _graphviz_install_dirs():
        if (bin_dir / exe).is_file():
            _append_tool_dir(str(bin_dir), "Graphviz")
            return str(bin_dir)
    return None


def _git_install_dirs() -> List[Path]:
    """Standard Git locations that may be missing from PATH.

    Apps such as Claude Desktop start their MCP servers with a bare PATH
    (on Windows, little beyond C:\\Windows\\System32), so a Git the user can
    run from a terminal is invisible to them. Windows: Git for Windows,
    installed for all users or just one, and scoop. macOS: Homebrew and
    MacPorts, as for Graphviz.
    """
    system = platform.system()
    if system == "Windows":
        dirs = [
            Path(os.environ[base]) / "Git" / "cmd"
            for base in ("ProgramFiles", "ProgramFiles(x86)")
            if os.environ.get(base)
        ]
        if os.environ.get("LOCALAPPDATA"):
            dirs.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Git" / "cmd")
        dirs.append(Path.home() / "scoop" / "shims")
        return dirs
    if system == "Darwin":
        return [
            Path(p) for p in ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin")
        ]
    return []


def add_git_to_path() -> Optional[str]:
    """Use a standard Git install that is not on PATH, as for Graphviz.

    Returns:
        The directory added to PATH, or None when nothing was changed.
    """
    if shutil.which("git"):
        return None
    exe = "git.exe" if platform.system() == "Windows" else "git"
    for bin_dir in _git_install_dirs():
        if (bin_dir / exe).is_file():
            _append_tool_dir(str(bin_dir), "Git")
            return str(bin_dir)
    return None


def _windows_saved_path() -> List[str]:
    """PATH entries saved for this machine and this user in the registry.

    Every installer (Git, Terraform, winget's Links folder, scoop) records
    itself here, so it is the PATH a new terminal would get, whatever the
    starting app passed on.
    """
    try:
        import winreg
    except ImportError:
        return []
    keys = (
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
        (winreg.HKEY_CURRENT_USER, "Environment"),
    )
    entries: List[str] = []
    for root, key in keys:
        try:
            with winreg.OpenKey(root, key) as handle:
                value, _ = winreg.QueryValueEx(handle, "Path")
        except OSError:
            continue
        entries += [os.path.expandvars(e) for e in str(value).split(";") if e.strip()]
    return entries


def restore_tool_paths() -> None:
    """Make Git, Graphviz and Terraform findable when started without PATH.

    On Windows, the user's and the machine's saved PATH entries that this
    process lacks are added first; then the standard Git and Graphviz
    locations. Entries already on PATH are left alone and keep priority.
    Safe to call more than once.
    """
    if platform.system() == "Windows":
        present = {
            e.rstrip("\\").lower()
            for e in os.environ.get("PATH", "").split(os.pathsep)
            if e
        }
        missing = []
        for entry in _windows_saved_path():
            key = entry.rstrip("\\").lower()
            if key not in present and Path(entry).is_dir():
                present.add(key)
                missing.append(entry)
        if missing:
            os.environ["PATH"] = os.pathsep.join(
                p for p in (os.environ.get("PATH", ""), *missing) if p
            )
    add_git_to_path()
    add_graphviz_to_path()


def neato_engine_error() -> Optional[str]:
    """Return Graphviz's error when `neato` cannot lay out a graph, else None.

    On Ubuntu 26.04+ and Debian testing the `neato` command comes with the
    `graphviz` package, but its layout engine is the separate
    libgvplugin-neato-layout8 package, so a PATH check passes and the first
    render fails. A trivial layout (a few milliseconds, nothing written)
    catches that. Only Linux splits the engine out, so other systems skip it.
    """
    if platform.system() != "Linux" or not shutil.which("neato"):
        return None
    try:
        result = subprocess.run(
            ["neato", "-Tdot"],
            input="graph {}",
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    if result.returncode == 0:
        return None
    return (result.stderr.strip().splitlines() or ["neato failed"])[0]


def _missing_tools(needs_terraform: bool) -> List[Tuple[Dict[str, Any], List[str]]]:
    """Each dependency with executables that are not installed, and which ones."""
    missing: List[Tuple[Dict[str, Any], List[str]]] = []
    for key, info in DEPENDENCIES.items():
        if key == "terraform" and not needs_terraform:
            continue
        not_found = []
        for exe in info["executables"] or [get_tf_binary()]:
            location = shutil.which(exe) or os.path.isfile(exe)
            if location:
                click.echo(f"  {exe} command detected: {location}")
            else:
                not_found.append(exe)
        if not_found:
            missing.append((info, not_found))
    return missing


def _require_neato_engine() -> None:
    """Exit with instructions when `neato` is installed without its engine."""
    engine_error = neato_engine_error()
    if not engine_error:
        return
    click.echo(
        click.style(
            f"\n  ERROR: Graphviz cannot run its neato layout engine: {engine_error}",
            fg="red",
            bold=True,
        )
    )
    click.echo(
        "\n  On Ubuntu 26.04+ and Debian testing it is a separate package:\n"
        "    sudo apt install libgvplugin-neato-layout8\n"
    )
    exit(1)


def check_dependencies(needs_terraform: bool = True) -> None:
    """Check if required command-line tools are available.

    Reports all missing dependencies together with OS-specific
    installation instructions and a link to the documentation.

    Args:
        needs_terraform: When False (graph JSON source), the Terraform /
            OpenTofu binary is not checked because it is never executed.
    """
    import sys

    bundle_dir = Path(__file__).parent
    sys.path.append(str(bundle_dir))

    restore_tool_paths()
    for tool, directory in TOOL_DIRS_ADDED:
        click.echo(f"  {tool} is installed but not on PATH; using {directory}")

    missing = _missing_tools(needs_terraform)
    if not missing:
        _require_neato_engine()
        return

    os_family = _get_os_family()

    click.echo("\n")
    for info, not_found in missing:
        exes_str = ", ".join(f"'{e}'" for e in not_found)
        click.echo(
            click.style(f"  ERROR: {exes_str} not found in PATH.", fg="red", bold=True)
        )
        click.echo(
            click.style(
                f"         {info['name']} is required but not installed.", fg="red"
            )
        )

    click.echo("\n  Install the missing dependencies:\n")
    for info, _ in missing:
        commands = info["install"].get(os_family, info["install"]["default"])
        for line in commands:
            click.echo(f"    {line}")

    click.echo("\n  For detailed installation instructions:")
    click.echo("    https://patrickchugh.github.io/terravision/installation/")
    click.echo("    https://github.com/patrickchugh/terravision#install\n")

    exit(1)


def check_terraform_version() -> None:
    """Validate the Terraform/OpenTofu version is compatible.

    Both engines report a ``v1.x.x`` line (``Terraform v1.x.x`` /
    ``OpenTofu v1.x.x``), so the same major-version check covers both.
    """
    binary = get_tf_binary()
    try:
        result = subprocess.run(
            [binary, "-version"], capture_output=True, text=True, check=True
        )
        version_output = result.stdout

        version_line = version_output.split("\n")[0]
        print(f"  {binary} version detected: {version_line}")
        tf_version = version_line.split(" ")[1].replace("v", "")
        version_major = tf_version.split(".")[0]

        if version_major != "1":
            click.echo(
                click.style(
                    f"\n  ERROR: {binary} version '{tf_version}' is not supported. Please upgrade to >= v1.0.0",
                    fg="red",
                    bold=True,
                )
            )
            exit(1)
    except (subprocess.CalledProcessError, IndexError, FileNotFoundError) as e:
        click.echo(
            click.style(
                f"\n  ERROR: Failed to check {binary} version: {e}",
                fg="red",
                bold=True,
            )
        )
        exit(1)


_WSL_DETECTED: Optional[bool] = None


def is_wsl() -> bool:
    """Detect whether we're running under WSL (1 or 2).

    Caches the result so repeated callers don't re-read /proc/version.
    """
    global _WSL_DETECTED
    if _WSL_DETECTED is not None:
        return _WSL_DETECTED
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        _WSL_DETECTED = True
        return True
    try:
        _WSL_DETECTED = "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        _WSL_DETECTED = False
    return _WSL_DETECTED


def wsl_open(path: Union[str, "Path"]) -> bool:
    """Open a file/URL on WSL via ``wslview``.

    WSL-only helper. Callers MUST gate this with ``is_wsl()`` and
    keep their non-WSL opener (``click.launch``, ``webbrowser.open``,
    Graphviz ``view=True``, etc.) for every other platform. We delegate
    to ``wslview`` (from the ``wslu`` package) because Linux's normal
    ``xdg-open`` lookup chain is broken on WSL — the WSL image has no
    real desktop database, so xdg-open finds no handler. ``wslview``
    calls back into Windows and uses the host's file associations.

    Returns ``True`` on success, ``False`` if ``wslview`` is missing or
    failed (a warning is printed in both cases).
    """
    target = str(path)
    try:
        subprocess.run(["wslview", target], check=True)
        return True
    except FileNotFoundError:
        click.echo(
            click.style(
                "  WSL detected but `wslview` is not installed. "
                "Install with: sudo apt install wslu",
                fg="yellow",
            ),
            err=True,
        )
        return False
    except subprocess.CalledProcessError as exc:
        click.echo(
            click.style(
                f"  wslview failed to open {target}: {exc}",
                fg="yellow",
            ),
            err=True,
        )
        return False
