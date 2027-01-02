"""
HTML Renderer for TerraVision interactive diagrams.

Generates self-contained HTML files with interactive architecture diagrams
using d3-graphviz (Graphviz compiled to WebAssembly) for in-browser rendering.
"""

import ast
import base64
import binascii
import copy
import gzip
import json
import os
import re
import webbrowser
from html import escape as _html_escape
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

import modules.review_findings as review_findings
from modules.security_scan import worst_first


def _favicon_data_uri() -> str:
    """The TerraVision logo as a data URI, so the page stays self-contained."""
    import base64

    path = (
        Path(__file__).resolve().parents[1]
        / "resource_images"
        / "terravision"
        / "terravision-icon.svg"
    )
    if not path.is_file():
        return ""
    return "data:image/svg+xml;base64," + base64.b64encode(path.read_bytes()).decode(
        "ascii"
    )


def _with_html_extension(outfile: str) -> str:
    """The output file name, ending in .html."""
    return outfile if outfile.endswith(".html") else outfile + ".html"


def _open_in_browser(output_path: str) -> None:
    """Open the finished page in the user's browser.

    On WSL, webbrowser.open's xdg-open fallback is broken, so route through
    wslview; everywhere else use webbrowser.open.
    """
    from modules.helpers import is_wsl, wsl_open

    abs_path = os.path.abspath(output_path)
    if is_wsl():
        wsl_open(abs_path)
    else:
        webbrowser.open(f"file://{abs_path}")


def render_html(
    tfdata: Dict[str, Any],
    show: bool,
    outfile: str,
    source: str,
) -> Optional[Dict[str, Any]]:
    """Main entry point for HTML diagram generation.

    Orchestrates DOT generation, icon embedding, metadata serialization,
    and HTML assembly into a single self-contained output file.

    Returns what a security scan and a state file showed (see
    ``review_findings.collect``), or None when neither was asked for.
    """
    import click
    import modules.drawing as drawing

    click.echo(
        click.style("\nGenerating Interactive HTML Diagram...", fg="white", bold=True)
    )

    # Handle empty graph edge case
    if not tfdata.get("graphdict", {}):
        output_path = _write_empty_diagram(_with_html_extension(outfile))
        click.echo(f"  Output file: {output_path}")
        click.echo("  Completed (no resources found)")
        if show:
            _open_in_browser(output_path)
        return None

    # Generate SVG with embedded icons using local Graphviz
    svg_string, icon_paths, node_id_map, cluster_id_map = drawing.generate_svg(
        tfdata, outfile, source
    )

    # Serialize metadata for embedding
    metadata = _serialize_metadata(tfdata)
    # Deployed values from a state file (visualise --state, issue #316)
    metadata["deployed"] = tfdata.get("deployed_state") or {}
    review = _add_review(
        metadata,
        tfdata,
        set(node_id_map.values()) | set(cluster_id_map.values()),
        Path(outfile).name,
    )
    metadata["node_id_map"] = node_id_map
    metadata["cluster_id_map"] = cluster_id_map
    metadata_json = json.dumps(metadata, indent=None, default=str)

    # Extract diagram title from annotations
    title = tfdata.get("annotations", {}).get(
        "title", "TerraVision Architecture Diagram"
    )

    # Assemble and write the HTML file
    output_path = _assemble_html(
        svg_string, metadata_json, _with_html_extension(outfile), title
    )
    click.echo(f"  Output file: {output_path}")
    if review:
        findings_path = findings_file(outfile)
        findings_path.write_text(review_findings.as_json(review), encoding="utf-8")
        click.echo(f"  Findings file: {findings_path.resolve()}")
    click.echo("  Completed!")

    if show:
        _open_in_browser(output_path)
    return review


def findings_file(outfile: str) -> Path:
    """Where a page's findings are written: beside it, under its name."""
    return Path(re.sub(r"\.html$", "", outfile) + ".findings.json")


def _add_review(
    metadata: Dict[str, Any], tfdata: Dict[str, Any], drawn: set, name: str
) -> Optional[Dict[str, Any]]:
    """Put security findings (issue #317) and differences from the state
    (issue #397) in the page's data, by address and by the node or box drawn.

    Returns what was found, or None when neither was asked for.
    """
    security = dict(tfdata.get("security_findings") or {})
    drift = tfdata.get("state_drift") or {}
    by_address = security.get("by_address") or {}
    marked = [d["address"] for d in drift.get("changed") or []]
    marked += drift.get("only_in_code") or []
    drawn_on = _drawn_nodes(
        [*by_address, *marked], drawn, metadata.get("original_name_map") or {}, tfdata
    )
    if by_address:
        security["by_node"] = _findings_by_drawn_node(by_address, drawn_on)
    metadata["security"] = security
    metadata["drawn_on"] = {a: nodes for a, nodes in drawn_on.items() if nodes}
    review = review_findings.collect(tfdata, drawn_on)
    if review and "differences" in review:
        metadata["differences"] = {
            **review["differences"],
            "by_node": _differences_by_drawn_node(drift, drawn_on),
            "only_in_state_values": drift.get("only_in_state_values") or {},
        }
    metadata["exports"] = review_findings.exports(review)
    metadata["export_name"] = re.sub(r"\.html$", "", name)
    return review


def _differences_by_drawn_node(
    drift: Dict[str, Any], drawn_on: Dict[str, List[str]]
) -> Dict[str, Dict[str, int]]:
    """How many changed values and undeployed resources each node stands for."""
    counts: Dict[str, Dict[str, int]] = {}
    changed = [d["address"] for d in drift.get("changed") or []]
    for kind, addresses in (
        ("changed", changed),
        ("not_deployed", drift.get("only_in_code") or []),
    ):
        for address in addresses:
            for node in drawn_on.get(address, []):
                entry = counts.setdefault(node, {"changed": 0, "not_deployed": 0})
                entry[kind] += 1
    return counts


def _variant_types(tfdata: Dict[str, Any]) -> Dict[str, set]:
    """Resource type -> the variant types it may be drawn as."""
    from modules.config_loader import load_config
    from modules.provider_detector import get_primary_provider_or_default

    try:
        provider = get_primary_provider_or_default(tfdata)
        entries = getattr(
            load_config(provider), f"{provider.upper()}_NODE_VARIANTS", {}
        )
    except Exception:  # noqa: BLE001 - a graph without provider config
        return {}
    variants = {}
    for base, choices in entries.items():
        values = choices.get("values", choices) if isinstance(choices, dict) else {}
        variants[base] = {v for v in values.values() if isinstance(v, str)}
    return variants


def _findings_by_drawn_node(
    by_address: Dict[str, list], drawn_on: Dict[str, List[str]]
) -> Dict[str, list]:
    """Findings keyed by the drawn node or box showing each resource, worst first."""
    result: Dict[str, list] = {}
    for address, items in by_address.items():
        for target in drawn_on.get(address, []):
            bucket = result.setdefault(target, [])
            bucket.extend(i for i in items if i not in bucket)
    for bucket in result.values():
        bucket.sort(key=worst_first)
    return result


def _drawn_nodes(
    addresses: Iterable[str],
    drawn: set,
    original_name_map: Dict[str, str],
    tfdata: Dict[str, Any],
) -> Dict[str, List[str]]:
    """The drawn nodes or boxes showing each resource.

    A resource is drawn under its own name or a numbered copy (``~1``), under
    a consolidated node (every log group as one CloudWatch node), as a
    variant of its type (``aws_rds_cluster.this`` as
    ``aws_rds_aurora_mysql.this``), as both (an ECS service as
    ``aws_fargate.ecs``), or renamed for what it guards (security
    group ``alb`` as ``alb_elb``). Try those in turn; what matches no drawn
    node stays in the page's lists only.
    """
    consolidated = _consolidated_prefixes(tfdata)
    variants = _variant_types(tfdata)

    def strip(name: str) -> str:
        return re.sub(r"\[[^\]]*\]$", "", name.split("~")[0])

    def short(name: str) -> str:
        return re.sub(r"^(module\.[^.\[]+(\[[^\]]+\])?\.)+", "", strip(name))

    def kind_name(name: str):
        kind, _, rest = short(name).partition(".")
        return kind, rest

    def is_variant(drawn_name: str, kind: str, name: str) -> bool:
        """Whether a node is ``kind.name`` drawn as a variant of its type."""
        drawn_kind, drawn_rest = kind_name(drawn_name)
        return drawn_rest == name and any(
            kind.startswith(base) and drawn_kind in types
            for base, types in variants.items()
        )

    def drawn_nodes_for(address: str) -> List[str]:
        """The drawn nodes the first rule that matches any finds."""
        kind, name = kind_name(address)
        rules = [
            lambda d: address in (d, d.split("~")[0])
            or original_name_map.get(d) in (address, strip(address)),
            lambda d: strip(d) == strip(address),
            lambda d: short(d) == short(address),
            lambda d: any(
                short(address).startswith(prefix) and short(d) == short(target)
                for prefix, target in consolidated.items()
            ),
            lambda d: is_variant(d, kind, name),
            lambda d: kind_name(d)[0] == kind
            and kind_name(d)[1].startswith(name + "_"),
            # The only drawn resource of its type
            lambda d: kind_name(d)[0] == kind
            and sum(1 for o in drawn if kind_name(o)[0] == kind) == 1,
            # Merged, and the merged icon drawn as a variant
            lambda d: any(
                short(address).startswith(prefix) and is_variant(d, *kind_name(target))
                for prefix, target in consolidated.items()
            ),
        ]
        matches = ([d for d in drawn if rule(d)] for rule in rules)
        return next((found for found in matches if found), [])

    return {address: drawn_nodes_for(address) for address in dict.fromkeys(addresses)}


def _write_empty_diagram(outfile: str) -> str:
    """Write a minimal HTML file with an empty-state message."""
    html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>TerraVision - No Resources</title>
<style>
body { font-family: -apple-system, sans-serif; background: #0a1628; color: #c8d6e5;
       display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
.empty { text-align: center; }
.empty h1 { color: #00d4ff; font-weight: 300; font-size: 32px; margin-bottom: 12px; }
.empty p { color: #5a7a9a; font-size: 14px; max-width: 480px; line-height: 1.5; }
</style>
</head>
<body>
<div class="empty">
<h1>No resources found</h1>
<p>The Terraform plan did not contain any resources to visualise.
Ensure your source contains valid Terraform configuration with at least one resource definition.</p>
</div>
</body>
</html>
"""
    output_path = str(Path.cwd() / outfile)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    return output_path


def _serialize_metadata(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Serialize tfdata metadata, original_metadata, and graphdict for HTML embedding.

    Deep copies the data, removes non-serializable keys, normalizes
    known-after-apply values, and adds synthetic instance info.
    """
    # The snapshot taken before drawing overwrites entries, if there is one
    drawn = tfdata.get("pre_draw_metadata", tfdata.get("meta_data", {}))
    metadata = _cleaned_metadata(drawn)
    for node in metadata:
        instance_info = _get_instance_info(node, tfdata)
        if instance_info:
            metadata[node]["_instance_info"] = instance_info
    return {
        "metadata": metadata,
        "original_metadata": _cleaned_metadata(tfdata.get("original_metadata", {})),
        "original_name_map": _original_names(tfdata),
        # How the code computes each attribute, as written in the .tf files
        "code": _code_expressions(tfdata),
        "graphdict": copy.deepcopy(tfdata.get("graphdict", {})),
        "resource_siblings": _resource_siblings(tfdata),
    }


def _cleaned_metadata(metadata: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Each node's attributes, ready for JSON."""
    return {
        node: _clean_metadata_dict(copy.deepcopy(attrs))
        for node, attrs in metadata.items()
        if isinstance(attrs, dict)
    }


def _original_names(tfdata: Dict[str, Any]) -> Dict[str, str]:
    """Drawn name -> plan name, for nodes renamed, merged or numbered."""
    plan = {
        k: v
        for k, v in tfdata.get("original_metadata", {}).items()
        if isinstance(v, dict)
    }
    renamed = tfdata.get("resource_name_map", {})
    found = {}
    for node, attrs in tfdata.get("meta_data", {}).items():
        if node in plan:
            continue
        original = next(
            (n for n in (renamed.get(node), node.rsplit("~", 1)[0]) if n in plan), None
        ) or _same_settings(attrs, plan)
        if original:
            found[node] = original
    return found


def _same_settings(attrs: Any, plan: Dict[str, Dict[str, Any]]) -> str | None:
    """The plan resource with the same distinctive setting as ``attrs``.

    A merged or variant node (aws_rds_aurora_mysql.this) keeps the metadata
    of the resource it came from (aws_rds_cluster.this), so a name they share
    identifies it.
    """
    if not isinstance(attrs, dict):
        return None
    for key in ("name", "cluster_identifier", "function_name", "bucket"):
        value = attrs.get(key)
        if value and isinstance(value, str) and value != "unknown":
            for node, original in plan.items():
                if original.get(key) == value:
                    return node
    return None


def _consolidated_prefixes(tfdata: Dict[str, Any]) -> Dict[str, str]:
    """Type prefix -> the single node its resources are merged into."""
    from modules.config_loader import load_config
    from modules.provider_detector import get_primary_provider_or_default

    try:
        provider = get_primary_provider_or_default(tfdata)
        entries = getattr(
            load_config(provider), f"{provider.upper()}_CONSOLIDATED_NODES", []
        )
    # Without the provider's config there are no merged nodes to add
    except Exception:
        return {}
    return {
        prefix: details.get("resource_name", "")
        for entry in entries
        for prefix, details in entry.items()
    }


def _module_and_type(node: str) -> tuple[str, str]:
    """A plan address's outermost module call, and the rest of it."""
    parts = node.split(".")
    if parts[0] == "module":
        return ".".join(parts[:2]), ".".join(parts[2:])
    return "", node


def _types_share_a_prefix(one: str, other: str) -> bool:
    """Whether one type's name starts with the other's."""
    return one.startswith(other) or other.startswith(one)


def _add_siblings(siblings: Dict[str, List[str]], members: List[str]) -> None:
    """Record each of ``members`` as a fellow of all the others."""
    if len(members) < 2:
        return
    for member in members:
        known = siblings.get(member, [])
        siblings[member] = known + [
            m for m in members if m != member and m not in known
        ]


def _resource_siblings(tfdata: Dict[str, Any]) -> Dict[str, List[str]]:
    """Plan resources to offer beside each node in the details panel.

    A merged node lists the resources it stands for, and each of those its
    fellows. Resources of one module whose types share a prefix
    (aws_route_table, aws_route_table_association) are fellows too.
    """
    plan = list(tfdata.get("original_metadata", {}))
    prefixes = _consolidated_prefixes(tfdata)
    merged: Dict[tuple[str, str], List[str]] = {}
    by_module: Dict[str, List[tuple[str, str]]] = {}
    for node in plan:
        module, rest = _module_and_type(node)
        by_module.setdefault(module, []).append((rest.split(".")[0], node))
        prefix = next((p for p in prefixes if rest.startswith(p)), None)
        if prefix is not None:
            merged.setdefault((module, prefix), []).append(node)

    siblings: Dict[str, List[str]] = {}
    for (module, prefix), members in merged.items():
        if prefixes[prefix]:
            name = f"{module}.{prefixes[prefix]}" if module else prefixes[prefix]
            siblings[name] = members
        _add_siblings(siblings, members)
    for resources in by_module.values():
        resources.sort(key=lambda r: r[0])
        for kind, node in resources:
            related = [
                n for k, n in resources if n != node and _types_share_a_prefix(k, kind)
            ]
            _add_siblings(siblings, [node, *related])
    return siblings


_COPY_SUFFIX = re.compile(r"~\d+$")
_INDEX = re.compile(r"\[[^\]]*\]")
_ONE_EXPRESSION = re.compile(r"\$\{(.*)\}", re.DOTALL)


def _source_types(tfdata: Dict[str, Any]) -> Iterator[tuple[str, Dict[str, Any]]]:
    """Each resource type in the parsed .tf source, with its resources by name."""
    for resources in (tfdata.get("all_resource") or {}).values():
        for element in resources if isinstance(resources, list) else []:
            if isinstance(element, dict):
                yield from element.items()


def _source_blocks(tfdata: Dict[str, Any]) -> Iterator[tuple[str, Dict[str, Any]]]:
    """Each resource in the .tf source: its address and its attributes."""
    for rtype, named in _source_types(tfdata):
        for name, attrs in named.items() if isinstance(named, dict) else ():
            if isinstance(attrs, dict):
                in_module = name.startswith("module.")
                yield name if in_module else f"{rtype}.{name}", attrs


def _computed_attributes(attrs: Dict[str, Any]) -> Dict[str, Any]:
    """The attributes whose value is an expression, as written."""
    return {
        k: _show_expression(v)
        for k, v in attrs.items()
        if "${" in json.dumps(v, default=str)
    }


def _source_addresses(address: str) -> tuple[str, str]:
    """The source block names a plan address may come from, best first.

    aws_subnet.a[0]~1 and module.m["k"].aws_x.y come from the blocks
    aws_subnet.a and module.m.aws_x.y; a nested module's resources are
    named after the innermost call.
    """
    base = _INDEX.sub("", _COPY_SUFFIX.sub("", address))
    parts = base.split(".")
    calls = [i for i, part in enumerate(parts[:-2]) if part == "module"]
    return base, ".".join(parts[calls[-1] :]) if calls else base


def _code_expressions(tfdata: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Plan address -> the attributes its code computes, as written.

    The plan shows only results: a ``count`` of 1, a name built with
    ``concat()``, an ARN "known after apply". The .tf source shows how each
    is derived. ``all_resource`` keeps the source unresolved (module
    resources are named ``module.<call>.<type>.<name>``), so for every plan
    address this returns the attributes whose value is an expression, for
    the details panel to show beside the value. Literal values are left
    out: the plan already shows them.
    """
    blocks: Dict[str, Dict[str, Any]] = {}
    for address, attrs in _source_blocks(tfdata):
        found = _computed_attributes(attrs)
        if found:
            blocks.setdefault(address, found)
    result = {}
    for address in tfdata.get("original_metadata") or {}:
        base, innermost = _source_addresses(address)
        found = blocks.get(base) or blocks.get(innermost)
        if found:
            result[address] = found
    return result


def _show_expression(value: Any) -> Any:
    """An HCL value as code: ``${var.x}`` becomes ``var.x``, a template
    such as ``neo-${var.env}`` keeps its quotes, at any depth."""
    if isinstance(value, dict):
        return {k: _show_expression(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_show_expression(v) for v in value]
    if isinstance(value, str):
        whole = _ONE_EXPRESSION.fullmatch(value)
        if whole and "${" not in whole.group(1):
            return whole.group(1)
        if "${" in value:
            return '"' + value + '"'
    return value


def _clean_metadata_dict(attrs: Dict[str, Any]) -> Dict[str, Any]:
    """Remove non-serializable keys and normalize known-after-apply values."""
    cleaned = {}
    for key, value in attrs.items():
        # Skip non-serializable node objects
        if key == "node":
            continue
        # Skip internal markers except _synthetic and _data_source
        if key.startswith("_") and key not in ("_synthetic", "_data_source"):
            continue
        # Replace boolean True for known-after-apply attributes
        if value is True and key not in (
            "_synthetic",
            "_data_source",
            "force_destroy",
            "get_password_data",
            "source_dest_check",
            "associate_public_ip_address",
            "user_data_replace_on_change",
            "enable_dns_support",
            "enable_dns_hostnames",
            "map_public_ip_on_launch",
        ):
            cleaned[key] = "Computed (known after apply)"
        else:
            cleaned[key] = _normalize_value(key, value)
    return cleaned


def _parse_python_repr(text: str) -> dict | list | None:
    """The dict or list that ``text`` is Python's repr of, or None."""
    if (text[:1], text[-1:]) not in (("[", "]"), ("{", "}")):
        return None
    try:
        parsed = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None
    return parsed if isinstance(parsed, (list, dict)) else None


def _normalize_string(key: str, value: str) -> Any:
    """A string attribute as the dict, list or decoded text it stands for."""
    stripped = value.strip()
    parsed = _parse_python_repr(stripped)
    if parsed is not None:
        # Recursively normalize nested values
        return _deep_normalize(parsed)

    # Detect base64-encoded user_data fields and decode them
    if key in ("user_data", "user_data_base64") and len(stripped) > 16:
        decoded_text = _try_decode_base64(stripped)
        if decoded_text is not None:
            return decoded_text

    # Clean up interpreter artifacts: trailing whitespace and surrounding quotes
    return _clean_string_value(stripped)


def _normalize_value(key: str, value: Any) -> Any:
    """Convert Python repr strings back to dicts/lists, decode base64 user_data,
    and clean up interpreter artifacts (extra quotes/whitespace)."""
    if isinstance(value, str):
        return _normalize_string(key, value)

    # Ensure the value is JSON-serializable
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


def _clean_string_value(s: str) -> str:
    """Clean up interpreter artifacts in a string value.

    - Strip leading/trailing whitespace
    - Strip surrounding double quotes if the entire value is wrapped in them
    - Strip ${...} Terraform expression wrappers, keeping inner reference
    - Replace literal "UNKNOWN" markers with <unknown>
    """
    import modules.helpers as helpers

    s = s.strip()
    # Strip ${...} Terraform expression wrappers using existing helper
    if "${" in s:
        s = helpers.remove_terraform_functions(s)
        # Also strip standalone ${...} that just wraps a reference
        s = re.sub(r"\$\{([^}]+)\}", r"\1", s)
    # If the whole string is wrapped in matching double quotes, unwrap once
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        inner = s[1:-1]
        if '"' not in inner:
            s = inner
    # Replace UNKNOWN markers (left by interpreter when value can't be resolved)
    s = s.replace('"UNKNOWN"', "<unknown>")
    return s.strip()


def _try_decode_base64(s: str) -> str | None:
    """Decode a base64 string, optionally gzip-decompressing it.

    Returns the decoded text if successful and looks like printable text,
    or None if decoding failed or result is binary.
    """
    # Strip surrounding quotes/whitespace
    candidate = s.strip().strip("\"'").strip()
    # Add missing base64 padding
    padding = (-len(candidate)) % 4
    candidate_padded = candidate + ("=" * padding)

    try:
        raw = base64.b64decode(candidate_padded, validate=True)
    except (binascii.Error, ValueError):
        return None

    # If it starts with gzip magic bytes (1f 8b 08), decompress
    if len(raw) >= 3 and raw[0] == 0x1F and raw[1] == 0x8B and raw[2] == 0x08:
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError):
            return None

    # Try to decode as UTF-8 text
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None

    # Only return if it looks like text (mostly printable chars)
    if not text:
        return None
    printable = sum(1 for c in text if c.isprintable() or c in "\n\t\r")
    if printable / len(text) < 0.95:
        return None
    return text


def _deep_normalize(obj: Any) -> Any:
    """Recursively normalize nested dicts/lists, ensuring JSON-serializable."""
    if isinstance(obj, dict):
        return {k: _deep_normalize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_deep_normalize(v) for v in obj]
    if isinstance(obj, str):
        return _clean_string_value(obj)
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    return str(obj)


def _get_instance_info(node_name: str, tfdata: Dict[str, Any]) -> Dict[str, Any] | None:
    """Extract instance numbering info for numbered resources (e.g., web~2)."""
    if "~" not in node_name:
        return None

    base_name, instance_str = node_name.rsplit("~", 1)
    try:
        instance_number = int(instance_str)
    except ValueError:
        return None

    # Strip [N] index from base_name for counting
    # e.g. "aws_efs_mount_target.this[1]" -> "aws_efs_mount_target.this"
    count_base = re.sub(r"\[\d+\]$", "", base_name)

    # Count total instances with the same base name (with or without [N] index)
    total = sum(
        1
        for name in tfdata.get("pre_draw_metadata", tfdata.get("meta_data", {}))
        if "~" in name and re.sub(r"\[\d+\]$", "", name.rsplit("~", 1)[0]) == count_base
    )

    # Determine if synthetic (from detect_and_set_counts) or real (from TF count/for_each)
    is_synthetic = False
    meta = tfdata.get("meta_data", {}).get(node_name, {})
    if isinstance(meta, dict):
        is_synthetic = meta.get("_synthetic", False)

    return {
        "instance_number": instance_number,
        "total_instances": total,
        "base_name": base_name,
        "is_synthetic": is_synthetic,
    }


_PLACEHOLDER = re.compile(r"\{\{(TITLE|FAVICON|D3_JS|SVG_CONTENT|METADATA_JSON)\}\}")


def _assemble_html(
    svg_string: str,
    metadata_json: str,
    outfile: str,
    title: str = "TerraVision Architecture Diagram",
) -> str:
    """Assemble the final self-contained HTML file.

    Reads the HTML template and vendored d3.js, embeds the pre-rendered SVG
    and metadata JSON, and writes the output file.

    Returns the path to the written file.
    """
    vendor_dir = Path(__file__).parent / "vendor"
    template_path = Path(__file__).parent / "templates" / "interactive.html"

    # Read template
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()

    # Read vendored d3.js (still needed for interactivity: zoom, click, animation)
    with open(vendor_dir / "d3.min.js", "r", encoding="utf-8") as f:
        d3_js = f.read()

    # The title comes from annotations and the metadata from the plan, so
    # neither may become markup. JSON strings may hold < > &, which
    # json.dumps leaves alone; as \u escapes they stay the same values for
    # the script but can never close the <script> block.
    safe_json = (
        metadata_json.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    values = {
        "TITLE": _html_escape(title),
        "FAVICON": _favicon_data_uri(),
        "D3_JS": d3_js,
        "SVG_CONTENT": svg_string,
        "METADATA_JSON": safe_json,
    }
    # One pass: text put into the page is never searched for placeholders
    # again, so a title or label holding "{{METADATA_JSON}}" stays literal.
    html = _PLACEHOLDER.sub(lambda m: values[m.group(1)], html)

    # Write output file
    output_path = str(Path.cwd() / outfile)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)

    return output_path
