"""Drawing module for TerraVision.

This module handles the rendering of Terraform infrastructure as architecture diagrams.
It processes the graph data structure and creates visual representations using Graphviz,
including nodes, clusters, connections, and edge labels.
"""

import base64
import datetime
import hashlib
import html
import importlib
import os
import pkgutil
import re
import subprocess
import sys
import tempfile
import warnings
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Dict, List, Tuple, Set, Any, Optional

import click
from graphviz import nohtml

try:
    _TERRAVISION_VERSION = version("terravision")
except PackageNotFoundError:
    _TERRAVISION_VERSION = "dev"

import modules.arrow_labels as arrow_labels
import modules.config_loader as config_loader
import modules.helpers as helpers
from modules.provider_detector import (
    get_primary_provider_or_default,
    get_provider_for_resource,
    SUPPORTED_PROVIDERS,
)

# Import base resource classes
# pylint: disable=unused-wildcard-import
from resource_classes import *

# Generic resources (always needed)
from resource_classes.generic.blank import Blank

# Track available classes - will be populated dynamically per provider
avl_classes = []
_loaded_provider = None

# User-configurable diagram sizing (set by CLI or YAML annotations)
DIAGRAM_FONTSIZE: Optional[int] = None
DIAGRAM_ICONSIZE: Optional[int] = None


_DEFAULT_FONTSIZE = 28
_DEFAULT_NODE_WIDTH = 2.8
_DEFAULT_NODE_HEIGHT = 2.8
_DEFAULT_ICON_NODE_HEIGHT = 3.8
_DEFAULT_NODESEP = 3.0
_DEFAULT_RANKSEP = 6.0


def _run_gvpr_label_shift(path_to_predot: str, outfile: str) -> Path:
    """Run the shiftLabel.gvpr post-processing script on a pre-rendered DOT file.

    Returns the path to the post-processed DOT file. Raises if gvpr fails so
    a stale or missing output file is never silently reused.
    """
    bundle_dir = Path(__file__).parent.parent
    path_to_script = Path.cwd() / bundle_dir / "shiftLabel.gvpr"
    path_to_postdot = Path.cwd() / f"{outfile}.dot"
    subprocess.run(
        [
            "gvpr",
            "-c",
            "-q",
            "-f",
            str(path_to_script),
            str(path_to_predot),
            "-o",
            str(path_to_postdot),
        ],
        check=True,
    )
    return path_to_postdot


def _apply_size_overrides(tfdata: Dict[str, Any]) -> None:
    """Apply user-specified fontsize/iconsize overrides to resource class defaults.

    Reads from DIAGRAM_FONTSIZE / DIAGRAM_ICONSIZE globals (set by CLI) and
    falls back to tfdata["annotations"] values. Scales the node layout box,
    spacing, and label height proportionally so larger text doesn't overflow
    cluster boundaries or overlap neighboring labels.
    """
    global DIAGRAM_FONTSIZE, DIAGRAM_ICONSIZE

    annotations = tfdata.get("annotations") or {}
    fontsize = DIAGRAM_FONTSIZE or annotations.get("fontsize")
    iconsize = DIAGRAM_ICONSIZE or annotations.get("iconsize")

    if not fontsize and not iconsize:
        return

    if fontsize:
        fontsize = int(fontsize)
        import math

        linear = fontsize / _DEFAULT_FONTSIZE
        sqrt_scale = math.sqrt(linear)

        Canvas._default_node_attrs["fontsize"] = str(fontsize)
        Cluster._default_graph_attrs["fontsize"] = str(int(24 * sqrt_scale))

        # Node layout box scales linearly with fontsize
        Canvas._default_node_attrs["width"] = f"{_DEFAULT_NODE_WIDTH * linear:.1f}"
        Canvas._default_node_attrs["height"] = f"{_DEFAULT_NODE_HEIGHT * linear:.1f}"

        # Spacing uses dampened sqrt scaling
        Canvas._default_graph_attrs["nodesep"] = f"{_DEFAULT_NODESEP * sqrt_scale:.1f}"
        Canvas._default_graph_attrs["ranksep"] = f"{_DEFAULT_RANKSEP * sqrt_scale:.1f}"

        Node._height = _DEFAULT_ICON_NODE_HEIGHT * linear

        Cluster._margin_scale = linear

    if iconsize:
        iconsize = int(iconsize)
        node_inches = iconsize / 72 + 1.0
        if fontsize:
            linear = fontsize / _DEFAULT_FONTSIZE
            node_inches = max(node_inches, _DEFAULT_NODE_WIDTH * linear)
            Canvas._default_node_attrs["width"] = f"{node_inches:.1f}"
            Canvas._default_node_attrs["height"] = f"{node_inches:.1f}"
            Node._height = _DEFAULT_ICON_NODE_HEIGHT * linear
        else:
            Canvas._default_node_attrs["width"] = f"{node_inches:.1f}"
            Canvas._default_node_attrs["height"] = f"{node_inches:.1f}"
            Node._height = node_inches + 1.0


def _load_provider_resources(provider: str) -> None:
    """Dynamically load resource classes for the specified cloud provider.

    Args:
        provider: Cloud provider name ('aws', 'azure', 'gcp')
    """
    global avl_classes, _loaded_provider

    # Skip if already loaded for this provider
    if _loaded_provider == provider:
        return

    # Map provider names to package names
    provider_packages = {
        "aws": "resource_classes.aws",
        "azure": "resource_classes.azure",
        "gcp": "resource_classes.gcp",
    }

    package_name = provider_packages.get(provider)
    if not package_name:
        click.echo(
            click.style(
                f"\nERROR: Unknown provider '{provider}'. Exiting.",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)

    # Import all submodules from the provider package
    try:
        package = importlib.import_module(package_name)
        package_path = Path(package.__file__).parent

        for _, module_name, _ in pkgutil.iter_modules([str(package_path)]):
            full_module_name = f"{package_name}.{module_name}"
            module = importlib.import_module(full_module_name)

            # Import all public names from the module into this module's namespace
            for name in dir(module):
                if not name.startswith("_"):
                    obj = getattr(module, name)
                    globals()[name] = obj

        # Update available classes list
        avl_classes = list(globals().keys())
        _loaded_provider = provider

    except ImportError as e:
        click.echo(
            click.style(
                f"\nERROR: Failed to load resource classes for provider '{provider}': {e}. Exiting.",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)


# Module-level constants that get set per-provider in render_diagram
# Initialize with empty defaults
CONSOLIDATED_NODES = []
GROUP_NODES = []
LOGICAL_GROUP_NODES = []
DRAW_ORDER = []
NODE_VARIANTS = {}
OUTER_NODES = []
AUTO_ANNOTATIONS = []
EDGE_NODES = []
SHARED_SERVICES = []
# Identity types: an arrow from one is a permission (<PROVIDER>_PERMISSION_SOURCES)
PERMISSION_SOURCES = []
GROUP_LINKS = []
ALWAYS_DRAW_LINE = []
OUTERMOST_BOXES = []

# The colours arrow labels may take, drawn without a ground of their own; none
# keeps the white ground. Set per provider from <PROVIDER>_EDGE_LABEL_COLORS.
EDGE_LABEL_COLORS = []
NEVER_DRAW_LINE = []


# ---------------------------------------------------------------------------
# Flow badge helpers (US5)
# ---------------------------------------------------------------------------


# Step badges are circles. Graphviz caps a rounded table cell's corner radius
# at a third of its size, so a cell can only ever be a rounded square; each
# badge is instead a small circle image that Graphviz itself renders once and
# caches here, keyed by its text and colour.
_BADGE_DIR = Path(tempfile.gettempdir()) / "terravision-badges"
_BADGE_FONTSIZE = 26
_DEFAULT_BADGE_COLOR = "#E74C3C"


def _badge_color(color: str) -> str:
    """A colour safe to pass to Graphviz, or the default for anything else."""
    color = str(color or "")
    return (
        color if re.fullmatch(r"#?[A-Za-z0-9]{1,20}", color) else _DEFAULT_BADGE_COLOR
    )


def _badge_diameter(text: str) -> int:
    """Circle diameter in points: 44 for one or two digits, wider for three."""
    return 44 + 13 * max(0, len(text) - 2)


def _badge_image(text: str, color: str) -> Path:
    """Path of a PNG of ``text`` on a filled circle of ``color``.

    The number is white, or dark on a light circle (yellow) where white
    would barely show.
    """
    color = _badge_color(color)
    ink = "#2D3436" if _label_ground(color) != "white" else "white"
    key = hashlib.sha256(
        f"{text}|{color}|{ink}|{_BADGE_FONTSIZE}|1".encode()
    ).hexdigest()
    path = _BADGE_DIR / f"badge-{key[:16]}.png"
    if path.is_file():
        return path
    _BADGE_DIR.mkdir(parents=True, exist_ok=True)
    diameter = _badge_diameter(text) / 72.0
    source = (
        "graph { bgcolor=transparent pad=0.01 "
        f"node [shape=circle style=filled fixedsize=true width={diameter:.3f} "
        f'fillcolor="{color}" color="{color}" penwidth=0 fontcolor="{ink}" '
        f'fontname="Sans-Serif" fontsize={_BADGE_FONTSIZE}] '
        f"b [label=<<B>{html.escape(text)}</B>>] }}"
    )
    partial = path.with_name(f"{path.stem}.{os.getpid()}.tmp")
    subprocess.run(
        ["dot", "-Tpng", "-Gdpi=300", "-o", str(partial)],
        input=source,
        text=True,
        check=True,
        capture_output=True,
    )
    os.replace(partial, path)
    return path


def _badge_cell(text: str, color: str, diameter: Optional[int] = None) -> str:
    """An HTML-label table cell holding the circle badge for ``text``."""
    size = diameter or _badge_diameter(text)
    src = html.escape(str(_badge_image(text, color)), quote=True)
    return (
        f'<TD FIXEDSIZE="TRUE" WIDTH="{size}" HEIGHT="{size}">'
        f'<IMG SRC="{src}" SCALE="TRUE"/></TD>'
    )


# Arrow labels: blue text on a white ground, so they read on any canvas
# (Google Cloud's is blue) and never vanish into the line beneath them.
_EDGE_LABEL_COLOR = "#5b9bd5"


def _label_ground(color: str) -> str:
    """The background that keeps text in *color* readable: dark for light
    text (yellow, white), white for everything else."""
    match = re.fullmatch(r"#?([0-9A-Fa-f]{6})", str(color or ""))
    if not match:
        return "white"
    r, g, b = (int(match.group(1)[i : i + 2], 16) / 255 for i in (0, 2, 4))
    luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "#2D3436" if luminance > 0.6 else "white"


def edge_label_cell(text: str, color: str = _EDGE_LABEL_COLOR) -> str:
    """An HTML-label table cell holding arrow-label text on a solid ground."""
    color = _badge_color(color)
    return (
        f'<TD BGCOLOR="{_label_ground(color)}"><FONT POINT-SIZE="28" COLOR="{color}">'
        f"{html.escape(str(text))}</FONT></TD>"
    )


def generate_badge_xlabel(
    step_numbers: List[int],
    color: str = _DEFAULT_BADGE_COLOR,
    colors: Optional[Dict[int, str]] = None,
) -> str:
    """Return an HTML-table xlabel badge for one or more step numbers.

    Args:
        step_numbers: Ordered list of step numbers to display in the badge.
        color: Colour of the badge circle.
        colors: Colour per step number (its flow's colour), overriding color.

    Returns:
        A Graphviz HTML-label string (angle-bracket delimited) suitable
        for use as an ``xlabel`` attribute on a node or edge.
    """
    # One circle per step, side by side, so a shared node's badge stays the
    # same size as any other instead of one ever larger circle.
    colors = colors or {}
    cells = "".join(_badge_cell(str(n), colors.get(n, color)) for n in step_numbers)
    return f'<<TABLE BORDER="0" CELLSPACING="4"><TR>{cells}</TR></TABLE>>'


def generate_legend_html(legend_entries: List[Dict[str, Any]]) -> str:
    """Build an HTML-table label string for the flow legend node.

    Args:
        legend_entries: Ordered list of dicts with keys ``step_number``,
            ``flow_name``, ``description``, ``xlabel``, ``detail``,
            ``color``.

    Returns:
        Graphviz HTML-label string (angle-bracket delimited).
    """
    if not legend_entries:
        return '<<TABLE BORDER="1" CELLBORDER="0" CELLSPACING="4" BGCOLOR="white"></TABLE>>'

    rows: List[str] = []
    current_flow: Optional[str] = None

    # Flow text is free text ("Client -> ALB", "R&D"); unescaped, a < > or &
    # breaks the HTML label and with it the whole render.
    for entry in legend_entries:
        flow = entry["flow_name"]
        if flow != current_flow:
            current_flow = flow
            rows.append(
                f'<TR><TD COLSPAN="3"><B>Flow: {html.escape(str(flow))}</B></TD></TR>'
            )

        num = str(entry["step_number"])
        xlabel = html.escape(str(entry.get("xlabel", "")))
        detail = html.escape(str(entry.get("detail", "")))
        badge = _badge_cell(num, entry.get("color", _DEFAULT_BADGE_COLOR), 36)
        rows.append(
            f"<TR>{badge}"
            f'<TD ALIGN="LEFT">{xlabel}</TD>'
            f'<TD ALIGN="LEFT">{detail}</TD>'
            f"</TR>"
        )

    body = "\n".join(rows)
    return (
        f'<<TABLE BORDER="1" CELLBORDER="0" CELLSPACING="4" BGCOLOR="white">\n'
        f"{body}\n"
        f"</TABLE>>"
    )


def generate_legend_drawio_html(legend_entries: List[Dict[str, Any]]) -> str:
    """The legend as draw.io HTML: CSS circles for the step numbers.

    The drawn legend's circles are images on this machine, which a draw.io
    file cannot use, so the draw.io export takes this version instead.
    """
    lines: List[str] = []
    current_flow: Optional[str] = None
    for entry in legend_entries:
        flow = entry["flow_name"]
        if flow != current_flow:
            current_flow = flow
            lines.append(f"<b>Flow: {html.escape(str(flow))}</b>")
        color = _badge_color(entry.get("color", _DEFAULT_BADGE_COLOR))
        text = " ".join(
            html.escape(str(entry.get(k) or "")) for k in ("xlabel", "detail")
        ).strip()
        lines.append(
            "<span style='display:inline-block;width:20px;height:20px;"
            f"line-height:20px;border-radius:50%;background:{color};color:#fff;"
            f"text-align:center;font-weight:bold'>{entry['step_number']}</span> "
            f"{text}"
        )
    return "<br>".join(lines)


def _apply_flow_badges(
    tfdata: Dict[str, Any],
    diagram: "Canvas",
    cloud_group: "Cluster",
) -> None:
    """Apply pre-computed flow badge xlabels to drawn nodes.

    Iterates ``tfdata["flow_badges"]`` and for each resource that has
    been drawn (has a ``node`` entry in ``meta_data``), sets the
    ``xlabel`` attribute on the underlying Graphviz node object.

    Edge badges are NOT applied here — they are applied during edge
    creation via ``tfdata["flow_edge_badges"]``.
    """
    flow_badges = tfdata.get("flow_badges") or {}
    if not flow_badges:
        return

    for resource, badge_html in flow_badges.items():
        meta = tfdata.get("meta_data", {}).get(resource)
        if not meta or "node" not in meta:
            continue
        node_obj = meta["node"]
        # Re-declare the node with the xlabel attribute.  In the
        # graphviz Python library calling .node() again with the same
        # ID simply appends a second node statement whose attributes
        # merge with the first.
        cluster = node_obj._cluster or diagram
        steps = (tfdata.get("flow_badge_steps") or {}).get(resource, [])
        colors = tfdata.get("flow_step_colors") or {}
        cluster.dot.node(
            node_obj._id,
            xlabel=badge_html,
            _flowsteps=",".join(str(n) for n in steps),
            _flowcolors=",".join(
                _badge_color(colors.get(n, _DEFAULT_BADGE_COLOR)) for n in steps
            ),
        )


def _badge_html(target: str, tfdata: Dict[str, Any]) -> Tuple[Optional[str], float]:
    """Graphviz HTML label for a badge drawn on *target*, or None if unbadged.

    A badge is an icon in the corner of the resource it applies to rather than
    a separate node wired up with a line. Every provider's architecture guide
    uses that convention for things which qualify a resource instead of sitting
    beside it - Azure NSGs, AWS security groups, GCP firewall rules - and drawn
    as ordinary nodes they read as devices traffic passes through, which they
    are not.

    Nothing here is provider-specific. A handler records {target: badge node}
    in tfdata["badges"] and the icon is taken from the badge resource's own
    node class, so any provider can badge any resource without adding code to
    this module.

    Returns (html, width_in_points). The width lets shiftLabel.gvpr pin the
    icon cell itself over the node's corner; graphviz only records where an
    xlabel ended up, never how wide it is.
    """
    # Compared without the ~N count suffix: handlers record badges before
    # create_multiple_resources() numbers the instances, so the names in
    # tfdata["badges"] are the pre-numbering ones and a literal lookup misses
    # every counted resource.
    badges = {k.split("~")[0]: v for k, v in (tfdata.get("badges") or {}).items()}
    badge_resource = badges.get(target.split("~")[0])
    if not badge_resource:
        return None, 0.0

    resource_type = helpers.get_no_module_name(badge_resource).split(".")[0]
    badge_class = _node_class_for(resource_type, tfdata)
    icon_dir = getattr(badge_class, "_icon_dir", None)
    icon_file = getattr(badge_class, "_icon", None)
    if not icon_dir or not icon_file:
        # Falls back to a generic class with no icon of its own; a badge is
        # only meaningful as a picture, so skip rather than draw a bare label.
        return None, 0.0

    repo_root = Path(os.path.abspath(os.path.dirname(__file__))).parent
    icon = f"{repo_root}/{icon_dir}/{icon_file}"
    name = helpers.node_label(badge_resource, tfdata)
    icon_pts = 64.0
    text_pts = len(name) * 22.0 * 0.55
    html = (
        '<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0"><TR>'
        f'<TD FIXEDSIZE="TRUE" WIDTH="{icon_pts:.0f}" HEIGHT="{icon_pts:.0f}">'
        f'<IMG SCALE="TRUE" SRC="{icon}"/></TD>'
        f'<TD><FONT POINT-SIZE="22">{name}</FONT></TD>'
        "</TR></TABLE>>"
    )
    return html, icon_pts + text_pts


def _badged_nodes(tfdata: Dict[str, Any]) -> Set[str]:
    """Resources already shown as a badge, so they must not draw twice.

    Returned without the ~N count suffix, for the same reason _badge_html()
    strips it - compare with resource.split("~")[0].
    """
    return {v.split("~")[0] for v in (tfdata.get("badges") or {}).values()}


def _drawn_node_inside(resource: str, tfdata: Dict[str, Any]):
    """Find any drawn node within a group, however deeply nested.

    A cluster-to-cluster edge still has to name two real nodes as endpoints;
    lhead/ltail only clip it back to the cluster borders.
    """
    seen = set()
    queue = [resource]
    while queue:
        current = queue.pop(0)
        if current in seen:
            continue
        seen.add(current)
        node = tfdata.get("meta_data", {}).get(current, {}).get("node")
        if node is not None and current != resource:
            return node
        # A link lists the group it points at, which is not inside this one
        link_types = {link["resource_type"] for link in GROUP_LINKS}
        if helpers.get_no_module_name(current).split(".")[0] in link_types:
            continue
        queue.extend(tfdata["graphdict"].get(current, []))
    return None


def _attributes_of(node: str, tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """A node's attributes, from the plan and the HCL together."""
    # Shared with the reference matching in graphmaker rather than
    # reimplemented, because a link needs BOTH metadata views and which one
    # holds the answer varies per attribute. A single peering shows it:
    #   virtual_network_name      'VNET.apps'   the plan resolved this
    #   remote_virtual_network_id True          only the HCL names the target
    # terravision plans against empty state, so anything the provider assigns
    # is usually unknown - reading the plan alone drew no peering at all.
    from modules.graphmaker import _resolved_metadata

    return _resolved_metadata(node, tfdata)


def _groups_by_identity(groups: List[str], tfdata: Dict[str, Any]) -> Dict[str, str]:
    """Every value a link resource might name a group by, and that group.

    The Terraform address is included because it is what survives when the
    id does not: the HCL expression left in place of an unknown id names
    its target as azurerm_virtual_network.generic_vnet["security"], which is
    the graph key rather than any provider identifier.
    """
    by_identity = {}
    for group in groups:
        by_identity[group.split("~")[0]] = group
        metadata = _attributes_of(group, tfdata)
        for key in ("id", "self_link", "name"):
            value = metadata.get(key)
            if isinstance(value, str) and value:
                by_identity[value] = group
    return by_identity


def _group_named_in(
    child: str, attribute: str, by_identity: Dict[str, str], tfdata: Dict[str, Any]
) -> Optional[str]:
    """The group that ``attribute`` of ``child`` refers to, if any."""
    reference = str(_attributes_of(child, tfdata).get(attribute, ""))
    return next(
        (
            g
            for identity, g in by_identity.items()
            if identity and identity in reference
        ),
        None,
    )


def _remote_group(
    child: str,
    link: Dict[str, Any],
    groups: List[str],
    by_identity: Dict[str, str],
    tfdata: Dict[str, Any],
) -> Optional[str]:
    """The group at the far end of the linking resource ``child``."""
    remote = _group_named_in(child, link["remote_attribute"], by_identity, tfdata)
    # A graph file has no attributes: the link lists the group it
    # connects to, and is listed in its own.
    if not remote and "all_resource" not in tfdata:
        remote = next(
            (g for g in tfdata["graphdict"].get(child, []) if g in groups), None
        )
    return remote


def _local_group(
    child: str,
    owner: str,
    link: Dict[str, Any],
    by_identity: Dict[str, str],
    tfdata: Dict[str, Any],
) -> str:
    """The group the linking resource ``child``, listed in ``owner``, belongs to.

    Prefer the link's own idea of which group that is. Graph parentage is
    unreliable here: a peering frequently ends up nested under the VNET it
    points AT rather than the one that declares it, which made both ends
    resolve to the same box and every line was skipped as a self-link.
    """
    local_attribute = link.get("local_attribute")
    if not local_attribute:
        return owner
    return _group_named_in(child, local_attribute, by_identity, tfdata) or owner


def _group_link_config(resource: str) -> Optional[Dict[str, Any]]:
    """The <PROVIDER>_GROUP_LINKS entry for a linking resource, else None."""
    resource_type = helpers.get_no_module_name(resource).split(".")[0]
    return next(
        (link for link in GROUP_LINKS if link["resource_type"] == resource_type), None
    )


def _group_link_ends(
    tfdata: Dict[str, Any], groups
) -> List[Tuple[str, str, str, Dict[str, Any]]]:
    """Find the two groups each linking resource connects.

    Returns ``(link, local group, remote group, link config)`` for every
    <PROVIDER>_GROUP_LINKS resource listed in one of ``groups`` whose other
    end is also one of ``groups``. A link declared from both sides appears
    once per side.
    """
    groups = list(groups)
    if not GROUP_LINKS or len(groups) < 2:
        return []

    by_identity = _groups_by_identity(groups, tfdata)
    ends = []
    for owner in groups:
        for child in tfdata["graphdict"].get(owner, []):
            link = _group_link_config(child)
            if not link:
                continue
            remote = _remote_group(child, link, groups, by_identity, tfdata)
            local = _local_group(child, owner, link, by_identity, tfdata)
            if remote and remote != local:
                ends.append((child, local, remote, link))
    return ends


def _plan_group_links(tfdata: Dict[str, Any]) -> None:
    """Record which linking resources will be drawn as a line between groups.

    Those are drawn as the line alone, with the provider's icon on it, not
    also as an icon inside one of the groups. A link whose other end is not
    in the diagram, such as a peering to another account's VPC, keeps its
    icon: it is all that shows the link exists.
    """
    groups = [node for node in tfdata["graphdict"] if helpers.is_group(node)]
    tfdata["group_link_nodes"] = sorted(
        {link for link, _, _, _ in _group_link_ends(tfdata, groups)}
    )


def _is_group_link(resource: str, tfdata: Dict[str, Any]) -> bool:
    """Whether ``resource`` is drawn as a line between groups, not an icon."""
    return resource in tfdata.get("group_link_nodes", ())


def _cluster_names(tfdata: Dict[str, Any]) -> Dict[str, str]:
    """Each drawn box's Graphviz cluster name, by its resource."""
    return {res: name for name, res in (tfdata.get("cluster_id_map") or {}).items()}


def _group_link_label(link: Dict[str, Any], colour: str) -> str:
    """The label on a line between two groups: its icon over its caption.

    An icon on the line, where the provider ships one, so the link
    reads as the service it is rather than a coloured line with a
    word next to it. Optional: providers without a peering icon fall
    back to the plain text label.
    """
    icon = link.get("icon")
    caption = link.get("label", "")
    if not icon:
        return caption
    repo_root = Path(os.path.abspath(os.path.dirname(__file__))).parent
    icon_path = f"{repo_root}/{icon}"
    # Stacked rather than side by side: these lines are clipped to
    # the gap between two cluster borders, and clumped VNETs leave
    # barely 100pt of it, so a wide label is squashed against the
    # boxes. Stacking halves the width it needs.
    return (
        '<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0">'
        '<TR><TD FIXEDSIZE="TRUE" WIDTH="96" HEIGHT="96">'
        f'<IMG SCALE="TRUE" SRC="{icon_path}"/></TD></TR>'
        f'<TR><TD><FONT POINT-SIZE="24" COLOR="{colour}">{caption}'
        "</FONT></TD></TR></TABLE>>"
    )


def _warn_undrawn_group_links(tfdata: Dict[str, Any], linked: Set[str]) -> None:
    """Name each link that is drawn neither as a line nor as an icon.

    A link that is not drawn as an icon must not vanish without a word.
    """
    link_types = {link["resource_type"] for link in GROUP_LINKS}
    for node in sorted(set(tfdata["graphdict"]).union(*tfdata["graphdict"].values())):
        node_type = helpers.get_no_module_name(node).split(".")[0]
        if node in linked or node_type not in link_types:
            continue
        if _is_group_link(node, tfdata) or node_type in tfdata["hidden"]:
            click.echo(
                click.style(
                    f"   WARNING: {node} is not drawn: could not tell which two "
                    "networks it connects",
                    fg="yellow",
                )
            )


def _draw_group_links(tfdata: Dict[str, Any], diagram) -> None:
    """Draw links between two group boxes as a clipped edge between the boxes.

    Some resources describe a relationship between two whole networks rather
    than anything inside them - VNet/VPC peerings, network peerings, transit
    gateway attachments. Drawn as an icon inside one of the groups they read as
    a device that lives there, which is not what they are.

    Graphviz has no true cluster-to-cluster edge, but with compound=true an edge
    between two member nodes is clipped at both cluster borders, so it reads as
    a link between the boxes themselves.

    Driven by <PROVIDER>_GROUP_LINKS so every provider gets this from config:
    each entry names the linking resource type and the attribute holding the
    remote group's identity.
    """
    clusters = _cluster_names(tfdata)
    linked = set()
    drawn_pairs = set()
    for child, owner, remote, link in _group_link_ends(tfdata, clusters):
        # These are declared from both sides; one line between them is enough
        pair = frozenset((owner, remote))
        if pair in drawn_pairs:
            linked.add(child)
            continue

        tail_node = _drawn_node_inside(owner, tfdata)
        head_node = _drawn_node_inside(remote, tfdata)
        if tail_node is None or head_node is None:
            continue
        linked.add(child)

        drawn_pairs.add(pair)
        colour = link.get("color", "#7B2CBF")
        diagram.dot.edge(
            tail_node._id,
            head_node._id,
            ltail=clusters[owner],
            lhead=clusters[remote],
            dir="both",
            color=colour,
            penwidth="4",
            xlabel=_group_link_label(link, colour),
            fontsize="24",
            fontcolor=colour,
            _grouplink="1",
        )
        tfdata.setdefault("group_links_drawn", []).append(
            f"{helpers.pretty_name(owner)} <-> {helpers.pretty_name(remote)}"
        )

    _warn_undrawn_group_links(tfdata, linked)


# Set per provider from <PROVIDER>_BOX_LINK_MINIMUM / _BOX_LINK_SKIP when a
# diagram is drawn; these are the defaults
BOX_LINK_MINIMUM = 3
BOX_LINK_SKIP = ["shared_services"]


def _box_of_each_member(tfdata: Dict[str, Any]) -> Dict[str, str]:
    """The logical box (not network) each resource is a member of."""
    member_box = {}
    for box, members in tfdata["graphdict"].items():
        box_type = helpers.get_no_module_name(box).split(".")[0]
        if box_type not in LOGICAL_GROUP_NODES or box.split(".")[-1] in BOX_LINK_SKIP:
            continue
        for member in members:
            if not helpers.is_group(member):
                member_box[member] = box
    return member_box


def _arrows_between_icons(tfdata: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Every arrow from one drawn icon to another: no boxes, nothing hidden."""
    not_icons = set(GROUP_NODES) | set(tfdata.get("hidden") or [])

    def is_icon(node: str) -> bool:
        return helpers.get_no_module_name(node).split(".")[0] not in not_icons

    return [
        (source, target)
        for source, targets in tfdata["graphdict"].items()
        if is_icon(source)
        for target in targets
        if is_icon(target)
    ]


def _has_label_or_step(tfdata: Dict[str, Any], source: str, target: str) -> bool:
    """Whether the arrow source -> target carries a label or a flow step."""
    if (source, target) in (tfdata.get("flow_edge_steps") or {}):
        return True
    labels = _origin_edge_labels(source, tfdata)
    return bool(labels and _label_for_destination(labels, target))


def _plan_box_links(tfdata: Dict[str, Any]) -> None:
    """Replace many arrows into or out of a box with one line from the box.

    When IAM roles in the IAM box each point at a Lambda in the Lambda box,
    or every Lambda in the box points at the same knowledge base, a dozen
    lines cross the diagram to say one thing. Three or more arrows between
    the members of a logical box (aws_group and its kind, not networks) and
    one other end, another such box or a single resource, become one line
    clipped at the box border. Other arrows are drawn as before, and which
    member uses which stays in the interactive HTML details (issue #314).
    An arrow with a label or a flow step keeps its own line, which has to
    show it.
    """
    member_box = _box_of_each_member(tfdata)
    pairs: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}
    for source, target in _arrows_between_icons(tfdata):
        tail = member_box.get(source, source)
        head = member_box.get(target, target)
        # Only a box at one end at least, and never within one box
        if tail == head or (tail == source and head == target):
            continue
        if _has_label_or_step(tfdata, source, target):
            continue
        pairs.setdefault((tail, head), []).append((source, target))
    tfdata["box_links"] = []
    tfdata["box_link_edges"] = set()
    for (tail, head), edges in sorted(pairs.items()):
        if len(edges) >= BOX_LINK_MINIMUM:
            tfdata["box_links"].append((tail, head, len(edges)))
            tfdata["box_link_edges"].update(edges)


def _in_box_link(tfdata: Dict[str, Any], source: str, target: str) -> bool:
    """Whether the arrow source -> target is drawn as part of a box line."""
    edges = tfdata.get("box_link_edges") or ()
    return (source, target) in edges or (target, source) in edges


def _box_link_end(name: str, clusters: Dict[str, str], tfdata: Dict[str, Any]):
    """The node an end of a box line is drawn to, and its cluster if a box."""
    if name in clusters:
        return _drawn_node_inside(name, tfdata), clusters[name]
    return (tfdata.get("meta_data", {}).get(name) or {}).get("node"), None


def _box_link_attrs(
    two_way: bool, tail_cluster: Optional[str], head_cluster: Optional[str]
) -> Dict[str, str]:
    """Graphviz attributes of a box line, clipped at each end that is a box."""
    attrs = {"dir": "both" if two_way else "forward", "penwidth": "3"}
    if tail_cluster:
        attrs["ltail"] = tail_cluster
    if head_cluster:
        attrs["lhead"] = head_cluster
    return attrs


def _draw_box_links(tfdata: Dict[str, Any], diagram) -> None:
    """Draw the lines planned by _plan_box_links, clipped at the box borders."""
    clusters = _cluster_names(tfdata)
    links = tfdata.get("box_links") or []
    planned = {(tail, head) for tail, head, _ in links}
    drawn = set()
    for tail, head, count in links:
        pair = frozenset((tail, head))
        if pair in drawn:
            continue
        tail_node, tail_cluster = _box_link_end(tail, clusters, tfdata)
        head_node, head_cluster = _box_link_end(head, clusters, tfdata)
        if tail_node is None or head_node is None:
            continue
        drawn.add(pair)
        attrs = _box_link_attrs((head, tail) in planned, tail_cluster, head_cluster)
        diagram.dot.edge(tail_node._id, head_node._id, _boxlink=str(count), **attrs)


def _node_class_for(resource_type: str, tfdata: Dict[str, Any]):
    """Return the icon class for a resource type, falling back to a generic one.

    Only the primary provider's icon package is loaded, so anything from a
    second provider (Route53 records in an Azure-primary plan) or any type with
    no icon yet used to fail the avl_classes check and vanish from the diagram
    with no message at all. Drawing a generic box is far better than silently
    losing infrastructure - and the warning says what to add an icon for.
    """
    node_class = getattr(sys.modules[__name__], resource_type, None)
    if node_class is not None:
        return node_class

    missing = tfdata.setdefault("missing_icons", [])
    if resource_type not in missing:
        missing.append(resource_type)
        click.echo(
            click.style(
                f"   WARNING: no icon for '{resource_type}', drawing a generic node",
                fg="yellow",
            )
        )
    return Blank


def _make_edge_with_badge(
    tfdata: Dict[str, Any],
    origin_resource: str,
    dest_resource: str,
    **edge_kwargs,
) -> "Edge":
    """Create an Edge, injecting a flow-badge xlabel if one exists.

    Checks ``tfdata["flow_edge_steps"]`` for steps on the
    ``(origin_resource, dest_resource)`` pair, which holds the steps written
    in either direction, and, if found, draws them as circles in the
    Edge's ``xlabel``, beside any edge label.
    """
    steps = (tfdata.get("flow_edge_steps") or {}).get((origin_resource, dest_resource))
    if not steps:
        return Edge(**edge_kwargs)
    # An edge label is also an xlabel, so the badge would replace it: draw
    # both in one label, circles first. _flowsteps and _edgetext keep the
    # parts apart for the draw.io export.
    text = edge_kwargs.pop("label", "") or ""
    edge_kwargs["_flowsteps"] = ",".join(str(n) for n in steps)
    colors = tfdata.get("flow_step_colors") or {}
    cells = "".join(
        _badge_cell(str(n), colors.get(n, _DEFAULT_BADGE_COLOR)) for n in steps
    )
    edge_kwargs["_flowcolors"] = ",".join(
        _badge_color(colors.get(n, _DEFAULT_BADGE_COLOR)) for n in steps
    )
    if text:
        edge_kwargs["_edgetext"] = nohtml(str(text))
        # The text takes its flow's colour when the flow sets one
        text_color = next(
            (
                colors[n]
                for n in steps
                if colors.get(n, _DEFAULT_BADGE_COLOR) != _DEFAULT_BADGE_COLOR
            ),
            _EDGE_LABEL_COLOR,
        )
        cells += edge_label_cell(text, text_color)
    edge_kwargs["xlabel"] = (
        f'<<TABLE BORDER="0" CELLSPACING="4"><TR>{cells}</TR></TABLE>>'
    )
    return Edge(**edge_kwargs)


# Title, footer and legend nodes size to their label. Every node otherwise
# inherits the icons' fixed 2.8in box, and the final render sizes the canvas
# from that box, so a wider label ran off the edge of a narrow diagram.
_SIZE_TO_LABEL = {"fixedsize": "false", "width": "0", "height": "0"}


def _add_legend_node(
    tfdata: Dict[str, Any],
    diagram: "Canvas",
) -> None:
    """Add a flow-legend HTML-table node to the diagram (if flows exist).

    The node is tagged with ``_legendnode="1"`` so the ``shiftLabel.gvpr``
    post-processor can position it below the footer.
    """
    legend_entries = tfdata.get("flow_legend_entries") or []
    if not legend_entries:
        return

    legend_html = generate_legend_html(legend_entries)
    setcluster(diagram)
    legend_style = {
        "_legendnode": "1",
        "_legendhtml": generate_legend_drawio_html(legend_entries),
        "shape": "plaintext",
        "label": legend_html,
        **_SIZE_TO_LABEL,
    }
    getattr(sys.modules[__name__], "Node")(**legend_style)


def _get_provider_config(tfdata: Dict[str, Any]):
    """Load provider-specific configuration dynamically.

    Args:
        tfdata: Terraform data dictionary with provider_detection

    Returns:
        Configuration module for detected provider
    """
    provider = get_primary_provider_or_default(tfdata)
    return config_loader.load_config(provider)


def _load_provider_constants(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Load provider-specific configuration constants.

    Args:
        tfdata: Terraform data dictionary

    Returns:
        Dictionary with provider-specific drawing constants
    """
    config = _get_provider_config(tfdata)
    provider = get_primary_provider_or_default(tfdata)
    provider_upper = provider.upper()

    return {
        "CONSOLIDATED_NODES": getattr(
            config, f"{provider_upper}_CONSOLIDATED_NODES", []
        ),
        "GROUP_NODES": getattr(config, f"{provider_upper}_GROUP_NODES", []),
        "LOGICAL_GROUP_NODES": getattr(
            config, f"{provider_upper}_LOGICAL_GROUP_NODES", []
        ),
        "DRAW_ORDER": getattr(config, f"{provider_upper}_DRAW_ORDER", []),
        "NODE_VARIANTS": getattr(config, f"{provider_upper}_NODE_VARIANTS", {}),
        "OUTER_NODES": getattr(config, f"{provider_upper}_OUTER_NODES", []),
        "AUTO_ANNOTATIONS": getattr(config, f"{provider_upper}_AUTO_ANNOTATIONS", []),
        "EDGE_NODES": getattr(config, f"{provider_upper}_EDGE_NODES", []),
        "SHARED_SERVICES": getattr(config, f"{provider_upper}_SHARED_SERVICES", []),
        "ALWAYS_DRAW_LINE": getattr(config, f"{provider_upper}_ALWAYS_DRAW_LINE", []),
        "OUTERMOST_BOXES": getattr(config, f"{provider_upper}_OUTERMOST_BOXES", []),
        "EDGE_LABEL_COLORS": getattr(config, f"{provider_upper}_EDGE_LABEL_COLORS", []),
        "NEVER_DRAW_LINE": getattr(config, f"{provider_upper}_NEVER_DRAW_LINE", []),
        "GROUP_LINKS": getattr(config, f"{provider_upper}_GROUP_LINKS", []),
        "PERMISSION_SOURCES": getattr(
            config, f"{provider_upper}_PERMISSION_SOURCES", []
        ),
        "BOX_LINK_MINIMUM": getattr(config, f"{provider_upper}_BOX_LINK_MINIMUM", 3),
        "BOX_LINK_SKIP": getattr(
            config, f"{provider_upper}_BOX_LINK_SKIP", ["shared_services"]
        ),
    }


def get_edge_labels(origin: Node, destination: Node, tfdata: Dict[str, Any]) -> str:
    """Extract custom edge labels for connections between nodes.

    Searches for user-defined edge labels in metadata, handling both direct
    resource matches and consolidated node patterns.

    Args:
        origin: Source node object
        destination: Destination node object
        tfdata: Terraform data dictionary containing meta_data with edge_labels

    Returns:
        Label string for the edge, or empty string if no label found
    """
    origin_resource = origin._attrs["tf_resource_name"]
    dest_resource = destination._attrs["tf_resource_name"]
    edge_labels_list = _origin_edge_labels(origin_resource, tfdata)
    if not edge_labels_list:
        return ""
    return _label_for_destination(edge_labels_list, dest_resource)


def _consolidated_prefix(resource: str) -> Optional[str]:
    """The consolidated prefix that renamed this node into what it is.

    Only a node named as the consolidated node (aws_ecs_service.ecs) has one,
    not every node whose type shares the prefix (aws_ecs_fargate.api).
    """
    name = helpers.get_no_module_name(resource).split("~")[0]
    for entry in CONSOLIDATED_NODES:
        prefix = next(iter(entry))
        if name.startswith(prefix) and name == entry[prefix].get("resource_name"):
            return prefix
    return None


def _origin_edge_labels(origin_resource: str, tfdata: Dict[str, Any]) -> List:
    """Edge labels from the origin itself, then from the node it was
    consolidated into.

    Checking the origin first matters when several nodes share a consolidated
    prefix (aws_ecs_fargate.a and .b both match aws_ecs): the first one with
    labels would otherwise lend them to all.
    """
    meta_data = tfdata["meta_data"]
    own_labels = _metadata_of(origin_resource, tfdata).get("edge_labels")
    prefix = _consolidated_prefix(origin_resource)
    if own_labels or not prefix:
        return own_labels or []
    for resource in helpers.list_of_dictkeys_containing(meta_data, prefix):
        labels = meta_data[resource].get("edge_labels")
        if labels:
            return labels
    return []


def _label_for_destination(edge_labels_list: List, dest_resource: str) -> str:
    """Match an edge label to the destination: an exact name first, so two
    targets sharing a consolidated prefix keep their own labels, then the
    consolidated pattern for a destination renamed by consolidation."""
    for labeldict in edge_labels_list:
        key = next(iter(labeldict))
        if key == dest_resource:
            return labeldict[key]
    # A numbered copy (~1, ~2) of the destination takes its original's label
    base = dest_resource.split("~")[0]
    if base != dest_resource:
        for labeldict in edge_labels_list:
            key = next(iter(labeldict))
            if key == base:
                return labeldict[key]
    prefix = _consolidated_prefix(dest_resource)
    if prefix:
        for labeldict in edge_labels_list:
            key = next(iter(labeldict))
            if key.startswith(prefix):
                return labeldict[key]
    return ""


def _node_extra_attrs(
    resource: str, resource_type: str, tfdata: Dict[str, Any]
) -> Dict[str, Any]:
    """Attributes that tell shiftLabel.gvpr about an edge node or a badge."""
    extra_attrs = {}
    if any(resource_type.startswith(e) for e in EDGE_NODES):
        extra_attrs["_edgenode"] = "1"
    # A badged resource carries its badge as an xlabel on its own icon,
    # mirroring how these are drawn by hand (a small shield on the NIC)
    node_badge, node_badge_w = _badge_html(resource, tfdata)
    if node_badge:
        extra_attrs["xlabel"] = node_badge
        extra_attrs["_badgewidth"] = f"{node_badge_w:.1f}"
        # graphviz drops xlabels wherever they fit; _badgenode tells
        # shiftLabel.gvpr to pin this one to the node card's top-right
        extra_attrs["_badgenode"] = "1"
    return extra_attrs


def _draw_new_node(
    resource: str,
    inGroup: Cluster,
    diagramCanvas: Canvas,
    tfdata: Dict[str, Any],
    drawn_resources: List[str],
) -> Node:
    """Create a resource's icon in its group and record that it is drawn."""
    resource_type = helpers.get_no_module_name(resource).split(".")[0]
    is_outer = resource_type in OUTER_NODES
    node_label = helpers.node_label(resource, tfdata)
    setcluster(diagramCanvas if is_outer else inGroup)
    nodeClass = _node_class_for(resource_type, tfdata)
    extra_attrs = _node_extra_attrs(resource, resource_type, tfdata)
    # Only pass outer_node for GCP nodes (they use it for border styling)
    if get_primary_provider_or_default(tfdata) == "gcp":
        extra_attrs["outer_node"] = is_outer
    newNode = nodeClass(label=node_label, tf_resource_name=resource, **extra_attrs)
    drawn_resources.append(resource)
    tfdata["meta_data"].setdefault(resource, {})["node"] = newNode
    tfdata.setdefault("node_id_map", {})[newNode._id] = resource
    return newNode


def _is_drawn(resource: str, tfdata: Dict[str, Any]) -> bool:
    """Whether a node has been created for the resource."""
    return "node" in tfdata["meta_data"].get(resource, {})


def _draw_circular_node(
    resource: str,
    node_connection: str,
    tfdata: Dict[str, Any],
    drawn_resources: List[str],
) -> None:
    """Draw a connected node that also points back at ``resource``.

    It is created here rather than through handle_nodes(), so it has to
    repeat the hidden check - otherwise anything reachable via a circular
    reference ignores the hide list entirely.
    """
    node_type = helpers.get_no_module_name(node_connection).split(".")[0]
    if node_type in tfdata["hidden"] or _is_group_link(node_connection, tfdata):
        return
    nodeClass = _node_class_for(node_type, tfdata)
    connectedNode = nodeClass(
        label=helpers.node_label(node_connection, tfdata),
        tf_resource_name=node_connection,
    )
    drawn_resources.append(node_connection)
    tfdata.setdefault("node_id_map", {})[connectedNode._id] = node_connection
    tfdata["meta_data"].update({node_connection: {"node": connectedNode}})
    # Defer the circular node's own connections so they
    # get processed after all nodes are drawn
    for dest in tfdata["graphdict"].get(node_connection, []):
        if dest != resource:
            tfdata["deferred_connections"].append((node_connection, dest))


def _draw_connected_node(
    resource: str,
    node_connection: str,
    cloudGroup: Cluster,
    diagramCanvas: Canvas,
    tfdata: Dict[str, Any],
    drawn_resources: List[str],
) -> None:
    """Draw the node an arrow from ``resource`` leads to, or defer the arrow."""
    graphdict = tfdata["graphdict"]
    # Auto-grouped resources wait so that they draw inside their group
    if node_connection not in graphdict or node_connection in tfdata.get(
        "auto_grouped_resources", set()
    ):
        tfdata["deferred_connections"].append((resource, node_connection))
        return

    if resource in graphdict.get(node_connection, []):
        if node_connection not in drawn_resources:
            _draw_circular_node(resource, node_connection, tfdata, drawn_resources)
        return

    node_type = helpers.get_no_module_name(node_connection).split(".")[0]
    connectedNode, _ = handle_nodes(
        node_connection,
        diagramCanvas if node_type in OUTER_NODES else cloudGroup,
        cloudGroup,
        diagramCanvas,
        tfdata,
        drawn_resources,
    )
    if connectedNode is None:
        # Defer connection if node couldn't be drawn yet
        tfdata["deferred_connections"].append((resource, node_connection))


def _track_connection(
    origin: Node, destination: Node, connected_nodes: Dict[str, List[str]]
) -> None:
    """Record a drawn arrow so that it is not drawn twice."""
    connected_nodes[origin._id] = helpers.append_dictlist(
        connected_nodes.get(origin._id) or [], destination._id
    )


def _arrow_style(
    origin_type: str, dest_type: str, permission: bool, tfdata: Dict[str, Any]
) -> str:
    """Line style of an arrow: dashed for a permission, else solid or hidden."""
    if permission:
        return "dashed"
    return "solid" if always_draw_edge(origin_type, dest_type, tfdata) else "invis"


def _draw_arrow(
    origin_resource: str, dest_resource: str, tfdata: Dict[str, Any]
) -> None:
    """Draw the arrow between two drawn nodes, unless it must be left out.

    Left out are arrows already drawn (this way, or the other way as a
    two-way line), arrows to shared services, and those a box line replaces.
    """
    originNode = tfdata["meta_data"][origin_resource]["node"]
    connectedNode = tfdata["meta_data"][dest_resource]["node"]
    connected_nodes = tfdata["connected_nodes"]
    if originNode == connectedNode or connectedNode._id in (
        connected_nodes.get(originNode._id) or []
    ):
        return

    origin_type = helpers.get_no_module_name(origin_resource).split(".")[0]
    dest_type = helpers.get_no_module_name(dest_resource).split(".")[0]
    permission = is_permission_edge(origin_resource, dest_resource, tfdata)
    if (
        not permission
        and not ok_to_connect(origin_type, dest_type)
        and not {origin_resource, dest_resource} & tfdata["floating"]
    ):
        return
    if _in_box_link(tfdata, origin_resource, dest_resource):
        return

    is_bidir = frozenset((origin_resource, dest_resource)) in tfdata.get(
        "bidirectional_edges", set()
    )
    originNode.connect(
        connectedNode,
        _make_edge_with_badge(
            tfdata,
            origin_resource,
            dest_resource,
            forward=True,
            reverse=is_bidir,
            label=get_edge_labels(originNode, connectedNode, tfdata),
            style=_arrow_style(origin_type, dest_type, permission, tfdata),
        ),
    )
    _track_connection(originNode, connectedNode, connected_nodes)
    # For bidirectional edges, also track the reverse to prevent duplicate
    if is_bidir:
        _track_connection(connectedNode, originNode, connected_nodes)


def handle_nodes(
    resource: str,
    inGroup: Cluster,
    cloudGroup: Cluster,
    diagramCanvas: Canvas,
    tfdata: Dict[str, Any],
    drawn_resources: List[str],
) -> Tuple[Node, List[str]]:
    """Recursively draw nodes and their connections in the diagram.

    Creates visual nodes for Terraform resources and establishes connections
    between them. Handles circular references and prevents duplicate drawings.

    Args:
        resource: Terraform resource name (e.g., 'aws_lambda_function.my_func')
        inGroup: Current cluster/group to add nodes to
        cloudGroup: Main cloud provider cluster
        diagramCanvas: Root canvas object for the diagram
        tfdata: Terraform data dictionary with graphdict and meta_data
        drawn_resources: List of already drawn resource names, added to in place

    Returns:
        Tuple of (created Node object, updated drawn_resources list)
    """
    resource_type = helpers.get_no_module_name(resource).split(".")[0]
    if resource_type in tfdata["hidden"] or _is_group_link(resource, tfdata):
        return None, drawn_resources

    # A resource drawn as a badge must not also appear as a standalone icon
    if resource.split("~")[0] in _badged_nodes(tfdata):
        return None, drawn_resources

    # Reuse existing node if already drawn
    if resource in drawn_resources:
        newNode = tfdata["meta_data"][resource]["node"]
    else:
        newNode = _draw_new_node(
            resource, inGroup, diagramCanvas, tfdata, drawn_resources
        )

    for node_connection in tfdata["graphdict"].get(resource) or []:
        node_type = helpers.get_no_module_name(node_connection).split(".")[0]
        if (
            helpers.is_group(node_connection)
            or node_type not in avl_classes
            or node_connection == resource
        ):
            continue
        if not _is_drawn(node_connection, tfdata):
            _draw_connected_node(
                resource,
                node_connection,
                cloudGroup,
                diagramCanvas,
                tfdata,
                drawn_resources,
            )
        # Not every node is drawn by now: some arrows were deferred above
        if tfdata["meta_data"].get(node_connection, {}).get("node"):
            _draw_arrow(resource, node_connection, tfdata)

    return newNode, drawn_resources


def always_draw_edge(origin: str, destination: str, tfdata: Dict[str, Any]) -> bool:
    """Determine if an edge should be visible in the diagram.

    Controls edge visibility based on configuration rules. By default, edges
    are visible unless the origin is in the NEVER_DRAW_LINE list.

    Args:
        origin: Origin resource type
        destination: Destination resource type
        tfdata: Terraform data dictionary

    Returns:
        True if edge should be visible (solid), False for invisible edge
    """
    if origin in NEVER_DRAW_LINE:
        return False
    return True


def is_permission_edge(
    origin_resource: str, dest_resource: str, tfdata: Dict[str, Any]
) -> bool:
    """Whether an arrow grants access rather than carries traffic.

    Either a grant turned into an arrow (a role assignment, recorded in the
    origin's meta_data["permission_edges"] by the provider's handler), or any
    arrow from an identity type (<PROVIDER>_PERMISSION_SOURCES), so a graph
    written by hand gets the same. Permission arrows are drawn dashed, and
    drawn even into the Shared Services box, where most grants point.
    """
    origin_type = helpers.get_no_module_name(origin_resource).split(".")[0]
    if origin_type in PERMISSION_SOURCES:
        return True
    granted = _metadata_of(origin_resource, tfdata).get("permission_edges")
    # Numbered copies (~1, ~2) carry their original's grants
    return bool(granted) and dest_resource.split("~")[0] in {
        target.split("~")[0] for target in granted
    }


def _metadata_of(resource: str, tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """A node's meta_data, or its pre-variant name's.

    The provider handlers record grants and edge labels on a node before
    handle_variants() renames it (a firewall VM to its appliance variant),
    and the rename leaves meta_data under the old name.
    """
    meta_data = tfdata["meta_data"]
    if meta_data.get(resource):
        return meta_data[resource]
    for source in helpers._variant_sources(resource, tfdata):
        if meta_data.get(source):
            return meta_data[source]
    return {}


def ok_to_connect(origin: str, destination: str) -> bool:
    """Determine if a connection should be created between two nodes.

    Prevents connections to/from shared services unless explicitly allowed,
    helping maintain proper diagram layout and ranking.

    Args:
        origin: Origin resource type
        destination: Destination resource type

    Returns:
        True if connection is allowed, False otherwise
    """
    ends = (origin, destination)
    return not any(end in SHARED_SERVICES for end in ends) or any(
        end in ALWAYS_DRAW_LINE for end in ends
    )


def _type_of(node: str) -> str:
    """A node's resource type, without its module."""
    return helpers.get_no_module_name(node).split(".")[0]


def _drawn_ends(node: str, links: List[str], tfdata: Dict[str, Any]) -> Set[str]:
    """The icons that an icon's arrows join, leaving out shared services."""
    joined = set()
    for link in links:
        drawn = _type_of(link) not in (*GROUP_NODES, *tfdata["hidden"])
        if drawn and (
            ok_to_connect(_type_of(node), _type_of(link))
            or is_permission_edge(node, link, tfdata)
        ):
            joined.update((node, link))
    return joined


def _floating_icons(tfdata: Dict[str, Any]) -> Set[str]:
    """Icons that would have neither a box nor an arrow without shared links.

    Arrows to shared services are left out because their box stands for them.
    A shared service outside that box needs its arrows, and so does an icon
    that has no others.
    """
    graph = tfdata["graphdict"]
    boxed, linked = set(), set()
    for node, links in graph.items():
        kind = _type_of(node)
        if kind in tfdata["hidden"] or kind in OUTERMOST_BOXES:
            continue
        if kind in GROUP_NODES:
            boxed.update(links)
        else:
            linked |= _drawn_ends(node, links, tfdata)
    return {
        node
        for node in graph
        if node not in boxed
        and (_type_of(node) in SHARED_SERVICES or node not in linked)
    }


def create_cluster_label_node(cluster_obj: Cluster) -> None:
    """Create a label node for clusters that have label metadata.

    Generates HTML table labels with optional icons and adds special
    attributes for gvpr positioning.

    Args:
        cluster_obj: Cluster object with label_text attribute
    """
    if not hasattr(cluster_obj, "label_text"):
        return

    # Cluster captions stay on a single line - shiftLabel.gvpr widens the box
    # to whatever the label needs, so there is no reason to stack "name (cidr)"
    # onto two rows.
    text = " ".join(cluster_obj.label_text.split())
    # A caption should not compete with the resource labels inside the box, and
    # a narrower label needs less of the box-widening in shiftLabel.gvpr, which
    # is what pushes neighbouring boxes into each other
    if text.strip():
        text = (
            '<FONT POINT-SIZE="' + str(CLUSTER_LABEL_FONTSIZE) + '">' + text + "</FONT>"
        )

    # Build HTML table label with icon and text (or just text if no icon)
    if hasattr(cluster_obj, "label_icon") and cluster_obj.label_icon is not None:
        icon_first = getattr(cluster_obj, "label_icon_first", True)
        # A cluster can ask for its icon at a specific size (the Azure logo is
        # a branding mark, not a glyph, so it wants to be bigger than a subnet
        # chevron). Without this an image renders at its natural size.
        icon_w = getattr(cluster_obj, "label_icon_width", None)
        icon_h = getattr(cluster_obj, "label_icon_height", None)
        if icon_w and icon_h:
            icon_cell = (
                f'<TD FIXEDSIZE="TRUE" WIDTH="{icon_w}" HEIGHT="{icon_h}">'
                f'<IMG SCALE="TRUE" SRC="{cluster_obj.label_icon}"/></TD>'
            )
        else:
            icon_cell = f'<TD><img src="{cluster_obj.label_icon}"/></TD>'

        cells = (
            icon_cell + f"<TD>{text}</TD>"
            if icon_first
            else f"<TD>{text}</TD>" + icon_cell
        )
        label_html = (
            '<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0"><TR>'
            + cells
            + "</TR></TABLE>>"
        )
    else:
        # A bare "<FONT ...>text</FONT>" string is not a valid DOT HTML label:
        # graphviz delimits HTML strings by *balanced* angle brackets, so the
        # ">" closing the FONT tag would end the label early and leave the
        # text dangling as a syntax error. Wrap in the outer <...> pair, as
        # the TABLE branch above already does.
        label_html = f"<{text}>" if text.strip() else text

    # Create label node with special attributes for gvpr positioning.
    #
    # fixedsize/width/height are overridden per-node so graphviz sizes the box
    # to the label instead of the 2.8in square in the graph-level node defaults.
    # That matters twice over: the box now actually contains its text, and the
    # measured width lands in the layout output where shiftLabel.gvpr can read
    # it to align the label's edge with the cluster's corner. Inheriting the
    # default made every label 2.8in wide no matter how long the text was, so
    # any offset computed from it drifted as soon as label lengths changed.
    #
    # The node is declared on the ROOT graph rather than inside the cluster.
    # shiftLabel.gvpr pins it to an absolute position anyway, so cluster
    # membership buys nothing - and a label wider than the resources it sits
    # under would otherwise stretch that cluster to fit, widening the whole
    # diagram for nothing.
    label_node_id = f"_label_{cluster_obj.dot.name}"
    cluster_type = cluster_obj.__class__.__name__
    diagram = getdiagram()
    target = diagram.dot if diagram is not None else cluster_obj.dot
    target.node(
        label_node_id,
        label=label_html,
        shape="plaintext",
        pin="true",
        fixedsize="false",
        width="0",
        height="0",
        _clusterlabel="1",
        _clusterid=cluster_obj.dot.name,
        _clustertype=cluster_type,
        _labelposition=cluster_obj.label_position,
    )


def _new_group_box(resource: str, resource_type: str, tfdata: Dict[str, Any]):
    """Create the box for a group: its name, address range and any badge."""
    node_label = helpers.node_label(resource, tfdata, is_group=True)
    cidr = helpers.get_cidr_label(resource, tfdata)
    if cidr:
        node_label = f"{node_label} ({helpers.dot_text(cidr)})"
    group_class = getattr(sys.modules[__name__], resource_type)
    # A badged group carries its badge in the corner of the box rather than
    # as a separate icon inside it
    badge, _badge_w = _badge_html(resource, tfdata)
    if not badge:
        return group_class(label=node_label)
    newGroup = group_class(label=node_label, badge_label=badge)
    newGroup.dot.graph_attr["labelloc"] = "t"
    newGroup.dot.graph_attr["labeljust"] = "r"
    return newGroup


def _members_of_nested_groups(resource: str, tfdata: Dict[str, Any]) -> Set[str]:
    """Everything inside the groups that ``resource`` contains, at any depth.

    Nodes that also live inside one of this group's nested groups must not
    be rank-wrapped at this level: a node can only be in one rankset, so
    ranking it here rips it out of its own cluster ("already in a rankset,
    deleted from cluster") and trips dot's mincross assertion. Azure zones
    hit this - the VMSS instances a zone contains are also direct graphdict
    children of the subnet and resource group.
    """
    nested_members: Set[str] = set()
    pending = [c for c in tfdata["graphdict"].get(resource, []) if helpers.is_group(c)]
    while pending:
        members = set(tfdata["graphdict"].get(pending.pop(), [])) - nested_members
        nested_members |= members
        pending.extend(member for member in members if helpers.is_group(member))
    return nested_members


def _draw_subgroup(
    newGroup: Cluster,
    cloudGroup: Cluster,
    diagramCanvas: Canvas,
    group: str,
    tfdata: Dict[str, Any],
    drawn_resources: List[str],
) -> List[str]:
    """Draw a group inside another, and return the id of one node in it.

    Clusters cannot be ranked directly, but ranking a member node drags its
    cluster with it, which is how the grid in handle_group() wraps subnets
    onto rows instead of one endless line. Empty when there is no such node.
    """
    subGroup, _ = handle_group(
        newGroup, cloudGroup, diagramCanvas, group, tfdata, drawn_resources
    )
    if subGroup is None:
        return []
    newGroup.subgraph(subGroup.dot)
    anchor = _drawn_node_inside(group, tfdata)
    return [] if anchor is None else [anchor._id]


def _draw_group_member(
    newGroup: Cluster,
    cloudGroup: Cluster,
    diagramCanvas: Canvas,
    resource: str,
    tfdata: Dict[str, Any],
    drawn_resources: List[str],
) -> Optional[Node]:
    """Draw a plain resource inside its group, and return its node."""
    node_type = helpers.get_no_module_name(resource).split(".")[0]
    newNode, _ = handle_nodes(
        resource,
        diagramCanvas if node_type in OUTER_NODES else cloudGroup,
        cloudGroup,
        diagramCanvas,
        tfdata,
        drawn_resources,
    )
    if newNode is None:
        return tfdata["meta_data"].get(resource, {}).get("node")
    # Don't overwrite HTML labels (GCP nodes have custom HTML tables)
    node_label = newNode._attrs.get("label", helpers.node_label(resource, tfdata))
    newGroup.add_node(newNode._id, label=node_label)
    return newNode


def _draw_group_contents(
    newGroup: Cluster,
    cloudGroup: Cluster,
    diagramCanvas: Canvas,
    resource: str,
    tfdata: Dict[str, Any],
    drawn_resources: List[str],
) -> Tuple[List[str], List[str]]:
    """Draw everything inside a group.

    Returns the ids to arrange in rows: of the group's own nodes, and of one
    node from each group nested in it.
    """
    child_node_ids: List[str] = []
    child_group_ids: List[str] = []
    nested_members = _members_of_nested_groups(resource, tfdata)
    # Logical groups that belong inside this box (see _adopting_container)
    # are drawn first, so their members land in them rather than loose here.
    adopted = [
        group
        for group in tfdata["graphdict"]
        if group not in drawn_resources
        and _adopting_container(group, tfdata) == resource
    ]
    for group in adopted:
        nested_members.update(tfdata["graphdict"].get(group, []))
        child_group_ids += _draw_subgroup(
            newGroup, cloudGroup, diagramCanvas, group, tfdata, drawn_resources
        )

    for child in tfdata["graphdict"].get(resource) or []:
        node_type = helpers.get_no_module_name(child).split(".")[0]
        if node_type in tfdata["hidden"]:
            continue
        if helpers.is_group(child):
            # handle_group() leaves out a type with no Cluster class
            child_group_ids += _draw_subgroup(
                newGroup, cloudGroup, diagramCanvas, child, tfdata, drawn_resources
            )
        # A plain resource type with no icon class still belongs here:
        # handle_nodes() draws it with the generic icon, and requiring a
        # class sent it outside its box.
        elif child != resource and not _is_group_link(child, tfdata):
            node = _draw_group_member(
                newGroup, cloudGroup, diagramCanvas, child, tfdata, drawn_resources
            )
            if node is not None and child not in nested_members:
                child_node_ids.append(node._id)
    return child_node_ids, child_group_ids


def handle_group(
    inGroup: Cluster,
    cloudGroup: Cluster,
    diagramCanvas: Canvas,
    resource: str,
    tfdata: Dict[str, Any],
    drawn_resources: List[str],
) -> Tuple[Cluster, List[str]]:
    """Recursively draw groups, subgroups, and their contained nodes.

    Creates cluster/group visual elements for resources like VPCs, subnets,
    and security groups, then populates them with their child resources.

    Args:
        inGroup: Parent cluster to add this group to
        cloudGroup: Main cloud provider cluster
        diagramCanvas: Root canvas object for the diagram
        resource: Terraform resource name for the group
        tfdata: Terraform data dictionary with graphdict and meta_data
        drawn_resources: List of already drawn resource names, added to in place

    Returns:
        Tuple of (created Cluster object, updated drawn_resources list)
    """
    resource_type = helpers.get_no_module_name(resource).split(".")[0]
    if resource_type not in avl_classes or resource_type in tfdata["hidden"]:
        return None, drawn_resources

    # Skip empty groups (groups with no children)
    # Empty subnets/groups cause layout issues where they get huge bounding boxes
    if not tfdata["graphdict"].get(resource):
        return None, drawn_resources

    if resource in drawn_resources:
        return None, drawn_resources

    # Create new group/cluster
    newGroup = _new_group_box(resource, resource_type, tfdata)
    targetGroup = diagramCanvas if resource_type in OUTER_NODES else inGroup
    # A box styled for one background (a GCP VPC's white label on the blue
    # cloud frame) restyles itself when it is placed inside another box
    if hasattr(newGroup, "placed_in"):
        newGroup.placed_in(on_cloud_frame=targetGroup is cloudGroup)
    targetGroup.subgraph(newGroup.dot)
    drawn_resources.append(resource)

    # Track cluster ID to terraform resource mapping for HTML renderer
    tfdata.setdefault("cluster_id_map", {})[newGroup.name] = resource

    # Create separate label node for clusters that have label metadata
    create_cluster_label_node(newGroup)

    child_node_ids, child_group_ids = _draw_group_contents(
        newGroup, cloudGroup, diagramCanvas, resource, tfdata, drawn_resources
    )

    # Wrap many children into a grid so a group cannot grow into one long row.
    # Applies to plain nodes and to nested groups alike - a VNET with several
    # subnets was previously laid out in a single line, which is most of why
    # these diagrams end up far wider than they are tall.
    _wrap_into_grid(newGroup, child_node_ids, MAX_NODES_PER_ROW)
    # Nested groups get invisible edges only. Ranking their member nodes here
    # would pull each node out of its own cluster ("already in a rankset,
    # deleted from cluster"), which corrupts the nesting and segfaults dot.
    _wrap_into_grid(newGroup, child_group_ids, MAX_GROUPS_PER_ROW, rank_rows=False)

    return newGroup, drawn_resources


def _wrap_into_grid(
    group: Cluster, node_ids: List[str], per_row: int, rank_rows: bool = True
) -> None:
    """Wrap node_ids into rows of per_row, joined by invisible column edges.

    Graphviz has no "wrap after N" option: you get one row unless something
    forces a new rank. Putting each row in a rank=same subgraph and joining the
    rows with invisible edges is the standard way to build a grid.

    rank_rows must be False when the ids belong to nested clusters: a node can
    only be in one rankset, so ranking it here removes it from its own cluster.
    The invisible edges alone still push later rows downwards.
    """
    if len(node_ids) <= per_row:
        return

    from graphviz import Digraph

    rows = [node_ids[i : i + per_row] for i in range(0, len(node_ids), per_row)]
    for row in rows:
        if rank_rows and len(row) > 1:
            rank_sub = Digraph()
            rank_sub.attr(rank="same")
            for nid in row:
                rank_sub.node(nid)
            group.dot.subgraph(rank_sub)
    # Vertical column edges hold the rows apart: row1[0]->row2[0], etc.
    for r in range(len(rows) - 1):
        for col in range(min(len(rows[r]), len(rows[r + 1]))):
            group.dot.edge(rows[r][col], rows[r + 1][col], style="invis")


# Cluster captions are deliberately smaller than resource labels
CLUSTER_LABEL_FONTSIZE = 20

MAX_NODES_PER_ROW = 3
# Groups are far wider than single icons, so wrap them sooner
MAX_GROUPS_PER_ROW = 2


def _is_drawable_group(resource: str, tfdata: Dict[str, Any]) -> bool:
    """True when handle_group() would draw resource as a box."""
    resource_type = helpers.get_no_module_name(resource).split(".")[0]
    return (
        helpers.is_group(resource)
        and resource_type in avl_classes
        and resource_type not in tfdata.get("hidden", [])
        and bool(tfdata["graphdict"].get(resource))
    )


def _group_descendants(resource: str, tfdata: Dict[str, Any]) -> Set[str]:
    """Every group nested anywhere below resource, following containment."""
    found: Set[str] = set()
    pending = [resource]
    while pending:
        for member in tfdata["graphdict"].get(pending.pop(), []):
            if member not in found and _is_drawable_group(member, tfdata):
                found.add(member)
                pending.append(member)
    return found


def _adopting_container(group: str, tfdata: Dict[str, Any]) -> Optional[str]:
    """The box a parentless logical group is drawn inside, or None.

    A logical group (aws_group, azurerm_group, tv_gcp_logical_group) that no
    box lists can still have every member listed by one box - Azure's
    automatic Shared Services group holds a registry, Key Vault and storage
    that the resource group lists too. The resource group drew first and
    claimed them, leaving the Shared Services box empty off to one side. The
    group belongs inside that box instead: the innermost one whose children
    include all of the group's members. Only drawing changes; the graph is
    left as it is.
    """
    group_type = helpers.get_no_module_name(group).split(".")[0]
    if group_type not in LOGICAL_GROUP_NODES or not _is_drawable_group(group, tfdata):
        return None
    graph = tfdata["graphdict"]
    if any(group in children for parent, children in graph.items() if parent != group):
        return None
    members = set(graph[group])
    candidates = [
        box
        for box, children in graph.items()
        if box != group and _is_drawable_group(box, tfdata) and members <= set(children)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda box: (len(graph[box]), box))


def _waits_for_parent_group(
    resource: str, tfdata: Dict[str, Any], drawn_resources: List[str]
) -> bool:
    """True when another, still undrawn, group will draw resource inside it.

    draw_objects() walks the provider's group types in a fixed order and puts
    each group it meets straight into the cloud box. A group whose parent type
    comes later in that order (a VPC inside a region or account, listed first
    in AWS_GROUP_NODES) was therefore drawn at the top level, and its parent
    found it already drawn and left it out. Deferring it lets the parent draw
    it through handle_group()'s recursion, so nesting follows the graph rather
    than the order of the type list. A parent that the group itself contains
    (a containment cycle) is ignored, so a cycle still draws.
    """
    parents = [
        parent
        for parent, children in tfdata["graphdict"].items()
        if parent != resource
        and resource in children
        and parent not in drawn_resources
        and _is_drawable_group(parent, tfdata)
    ]
    adopter = _adopting_container(resource, tfdata)
    if adopter and adopter not in drawn_resources:
        return True
    if not parents:
        return False
    descendants = _group_descendants(resource, tfdata)
    return any(parent not in descendants for parent in parents)


def _draw_top_level(
    resource: str,
    cloudGroup: Cluster,
    diagramCanvas: Canvas,
    tfdata: Dict[str, Any],
    drawn_resources: List[str],
) -> None:
    """Draw one resource that is in no box: a group, or a standalone node."""
    resource_type = helpers.get_no_module_name(resource).split(".")[0]
    targetGroup = diagramCanvas if resource_type in OUTER_NODES else cloudGroup

    if not helpers.is_group(resource):
        handle_nodes(
            resource, targetGroup, cloudGroup, diagramCanvas, tfdata, drawn_resources
        )
        return

    # Groups need a real Cluster class, but a plain node with no icon
    # class still gets drawn via the generic fallback in handle_nodes()
    if resource_type not in avl_classes or _waits_for_parent_group(
        resource, tfdata, drawn_resources
    ):
        return
    node_groups, _ = handle_group(
        targetGroup, cloudGroup, diagramCanvas, resource, tfdata, drawn_resources
    )
    if node_groups is not None:
        targetGroup.subgraph(node_groups.dot)


def draw_objects(
    node_type_list: List[Any],
    all_drawn_resources_list: List[str],
    tfdata: Dict[str, Any],
    diagramCanvas: Canvas,
    cloudGroup: Cluster,
) -> List[str]:
    """Iterate through resources and draw groups or nodes based on type.

    Main loop that processes resources in the specified order, delegating
    to handle_group for cluster resources or handle_nodes for regular nodes.

    Args:
        node_type_list: List of node types to process in this iteration
        all_drawn_resources_list: List of already drawn resource names, added
            to in place
        tfdata: Terraform data dictionary with graphdict
        diagramCanvas: Root canvas object for the diagram
        cloudGroup: Main cloud provider cluster

    Returns:
        Updated list of drawn resource names
    """
    if not tfdata.get("hidden"):
        tfdata["hidden"] = list()
    for node_type in node_type_list:
        # Extract node type string from dict or use directly
        if isinstance(node_type, dict):
            node_check = str(list(node_type.keys())[0])
        else:
            node_check = node_type

        # Process each resource in the graph
        for resource in tfdata["graphdict"]:
            resource_type = helpers.get_no_module_name(resource).split(".")[0]
            if (
                resource_type.startswith(node_check)
                and resource not in all_drawn_resources_list
            ):
                _draw_top_level(
                    resource,
                    cloudGroup,
                    diagramCanvas,
                    tfdata,
                    all_drawn_resources_list,
                )

    return all_drawn_resources_list


def _use_provider_constants(tfdata: Dict[str, Any]) -> None:
    """Set this module's drawing constants to the detected provider's."""
    global CONSOLIDATED_NODES, GROUP_NODES, DRAW_ORDER, NODE_VARIANTS
    global LOGICAL_GROUP_NODES
    global OUTER_NODES, AUTO_ANNOTATIONS, EDGE_NODES, SHARED_SERVICES
    global ALWAYS_DRAW_LINE, NEVER_DRAW_LINE, GROUP_LINKS, PERMISSION_SOURCES
    global BOX_LINK_MINIMUM, BOX_LINK_SKIP, OUTERMOST_BOXES, EDGE_LABEL_COLORS

    constants = _load_provider_constants(tfdata)
    CONSOLIDATED_NODES = constants["CONSOLIDATED_NODES"]
    GROUP_NODES = constants["GROUP_NODES"]
    LOGICAL_GROUP_NODES = constants["LOGICAL_GROUP_NODES"]
    DRAW_ORDER = constants["DRAW_ORDER"]
    NODE_VARIANTS = constants["NODE_VARIANTS"]
    OUTER_NODES = constants["OUTER_NODES"]
    AUTO_ANNOTATIONS = constants["AUTO_ANNOTATIONS"]
    EDGE_NODES = constants["EDGE_NODES"]
    SHARED_SERVICES = constants["SHARED_SERVICES"]
    ALWAYS_DRAW_LINE = constants["ALWAYS_DRAW_LINE"]
    OUTERMOST_BOXES = constants["OUTERMOST_BOXES"]
    EDGE_LABEL_COLORS = constants["EDGE_LABEL_COLORS"]
    NEVER_DRAW_LINE = constants["NEVER_DRAW_LINE"]
    GROUP_LINKS = constants["GROUP_LINKS"]
    PERMISSION_SOURCES = constants["PERMISSION_SOURCES"]
    BOX_LINK_MINIMUM = constants["BOX_LINK_MINIMUM"]
    BOX_LINK_SKIP = constants["BOX_LINK_SKIP"]


def _hide_other_clouds(tfdata: Dict[str, Any], provider: str) -> None:
    """Hide the resources of every cloud but the one being drawn.

    Only one provider's icon set is loaded, and clusters/grouping rules are
    all that provider's, so resources from another cloud cannot be placed
    meaningfully. Skip them rather than scatter them loose, but say so - a
    missing resource should never be a silent surprise.
    """
    foreign = set()
    for resource in tfdata["graphdict"]:
        other = get_provider_for_resource(resource)
        if other in SUPPORTED_PROVIDERS and other != provider:
            foreign.add(helpers.get_no_module_name(resource).split(".")[0])
    if not foreign:
        return
    tfdata["hidden"] = sorted(set(tfdata["hidden"]) | foreign)
    click.echo(
        click.style(
            f"\nSkipping {len(foreign)} resource type(s) from other clouds "
            f"({', '.join(sorted(foreign))}) - diagrams render one provider "
            "at a time.",
            fg="yellow",
        )
    )


def _plan_flow_badges(tfdata: Dict[str, Any]) -> None:
    """Work out the flow badges and legend (US5) before drawing starts."""
    from modules.annotations import compute_flow_step_numbers, resolve_annotation_names

    # Variant renames and count numbering happen after annotations are
    # applied, so flow steps written against Terraform addresses are
    # translated to the names actually drawn before badges are placed.
    if tfdata.get("annotations"):
        tfdata["annotations"] = resolve_annotation_names(tfdata["annotations"], tfdata)
    flows = (tfdata.get("annotations") or {}).get("flows") or {}
    node_badges, edge_badges, legend_entries = compute_flow_step_numbers(flows)
    # A flow's colour paints its steps on the diagram as well as the legend
    step_colors = {
        e["step_number"]: e.get("color", _DEFAULT_BADGE_COLOR) for e in legend_entries
    }
    tfdata["flow_step_colors"] = step_colors
    tfdata["flow_badges"] = {
        res: generate_badge_xlabel(sorted(nums), colors=step_colors)
        for res, nums in node_badges.items()
    }
    # The step numbers too: the draw.io export draws its own badges from them.
    tfdata["flow_badge_steps"] = {
        res: sorted(nums) for res, nums in node_badges.items()
    }
    # A badge marks the connection, not the arrowhead: a step written against
    # the arrow ("result returned to the client") still badges that line,
    # and steps in both directions share one badge.
    edge_steps: Dict[tuple, set] = {}
    for (src, tgt), nums in edge_badges.items():
        for key in ((src, tgt), (tgt, src)):
            edge_steps.setdefault(key, set()).update(nums)
    tfdata["flow_edge_badges"] = {
        key: generate_badge_xlabel(sorted(nums), colors=step_colors)
        for key, nums in edge_steps.items()
    }
    tfdata["flow_edge_steps"] = {key: sorted(nums) for key, nums in edge_steps.items()}
    tfdata["flow_legend_entries"] = legend_entries


def _new_cloud_group(provider: str) -> Cluster:
    """The box around the whole cloud, such as AWSGroup; exits if there is none."""
    provider_group_name = provider.upper() + "Group"
    cloud_group_class = globals().get(provider_group_name)
    if cloud_group_class is None:
        click.echo(
            click.style(
                f"\nERROR: No group class '{provider_group_name}' found for provider '{provider}'. Exiting.",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)
    return cloud_group_class()


def _add_title_node(title: str, diagram: Canvas) -> None:
    """Add the title as a node at the top (positioned by gvpr)."""
    setcluster(diagram)
    title_style = {
        "_titlenode": "1",
        "shape": "plaintext",
        "fontsize": "56",
        "fontname": "Sans-Serif",
        "fontcolor": "#2D3436",
        # Annotation text: escaped, or a title like '<x> URL="..." y=<z>'
        # would be written unquoted and add a link to the diagram
        "label": helpers.dot_text(title),
        **_SIZE_TO_LABEL,
    }
    getattr(sys.modules[__name__], "Node")(**title_style)


def _add_footer_node(source: str, diagram: Canvas) -> None:
    """Add the footer: version, time and source (positioned by gvpr).

    An HTML table rather than a record, so it can carry the TerraVision logo;
    it sizes to its text. If it grows much wider than 18in, the ±750pt row
    offsets in shiftLabel.gvpr (footer and legend sharing one row) need to
    move with it. _footertext holds the same text in record syntax for the
    draw.io subtitle.
    """
    # Set context to main diagram so footer is outside all clusters
    setcluster(diagram)
    generated = f"Machine generated using TerraVision v{_TERRAVISION_VERSION}"
    timestamp = _footer_timestamp()
    # Graphviz expands \G, \N and the like even in HTML labels, and no escape
    # stops it, so C:\dev\GitLab printed as C:\dev%1itLab (issue #219).
    # Windows reads forward slashes as well.
    source = str(source).replace("\\", "/")
    footer_style = {
        "_footernode": "1",
        "_footertext": f"{generated} | {{ Timestamp: | Source: }} | {{ {timestamp} | {_record_escape(source)} }}",
        "shape": "plaintext",
        "fontsize": "20",
        "margin": "0",
        "label": _footer_html(generated, timestamp, source),
        **_SIZE_TO_LABEL,
    }
    getattr(sys.modules[__name__], "Node")(**footer_style)


def _draw_resources(
    tfdata: Dict[str, Any], diagram: Canvas, cloudGroup: Cluster
) -> None:
    """Draw every node, group and arrow of the graph."""
    # Track already drawn resources to prevent duplicates
    all_drawn_resources_list: List[str] = []
    tfdata["connected_nodes"] = dict()
    tfdata["deferred_connections"] = list()

    # Draw resources in predefined order for optimal layout
    for node_type_list in DRAW_ORDER:
        # Outer nodes go directly on canvas, others in cloud group
        setcluster(diagram if node_type_list == OUTER_NODES else cloudGroup)
        all_drawn_resources_list = draw_objects(
            node_type_list, all_drawn_resources_list, tfdata, diagram, cloudGroup
        )

    # Process deferred connections after all nodes are drawn
    for origin_resource, dest_resource in tfdata["deferred_connections"]:
        if _is_drawn(dest_resource, tfdata) and _is_drawn(origin_resource, tfdata):
            _draw_arrow(origin_resource, dest_resource, tfdata)


def _build_diagram(
    tfdata: Dict[str, Any],
    outfile: str,
    source: str,
    outformat: str,
    show: bool,
    announce_render: bool = False,
):
    """Build the complete Graphviz diagram and run gvpr post-processing.

    Shared by generate_dot() (DOT/SVG/HTML path) and render_diagram()
    (image/draw.io path): loads provider constants, draws all nodes, groups
    and deferred connections, adds title/footer/legend, pre-renders the DOT
    file and applies the shiftLabel.gvpr positioning script.

    Returns:
        Tuple of (canvas, path_to_predot, path_to_postdot). The canvas is left
        set as the active diagram — callers must call setdiagram(None) when
        they are finished with it.
    """
    provider = get_primary_provider_or_default(tfdata)

    # Dynamically load resource classes for the detected provider
    _load_provider_resources(provider)
    _use_provider_constants(tfdata)

    # Refresh the hide list from the provider config rather than trusting what
    # a replay file captured. A tfdata.json written before a hide rule existed
    # would otherwise keep drawing nodes the config now says to leave out.
    hide_nodes = getattr(
        _get_provider_config(tfdata), f"{provider.upper()}_HIDE_NODES", []
    )
    tfdata["hidden"] = sorted(set(tfdata.get("hidden") or []) | set(hide_nodes))
    _plan_group_links(tfdata)
    _plan_box_links(tfdata)
    _hide_other_clouds(tfdata, provider)
    tfdata["floating"] = _floating_icons(tfdata)

    _apply_size_overrides(tfdata)

    # Snapshot meta_data before drawing (drawing overwrites entries with {"node": ...})
    # Used by HTML renderer to show metadata for drawn resources
    import copy as _copy

    tfdata["pre_draw_metadata"] = _copy.deepcopy(tfdata.get("meta_data", {}))
    _plan_flow_badges(tfdata)

    # Initialize diagram canvas
    title = tfdata["annotations"].get("title") or "Cloud Architecture Diagram"
    # Use 'neato' engine for all providers with neato_no_op=2
    # GCP diagrams use black connectors per Google reference architecture style
    edge_attr = {"color": "#000000"} if provider == "gcp" else {}
    myDiagram = Canvas(
        "",
        filename=outfile,
        outformat=outformat,
        show=show,
        direction="TB",
        engine="neato",
        edge_attr=edge_attr,
    )
    setdiagram(myDiagram)
    _add_title_node(title, myDiagram)

    # Create main cloud provider boundary
    cloudGroup = _new_cloud_group(provider)
    setcluster(cloudGroup)
    _draw_resources(tfdata, myDiagram, cloudGroup)

    # Apply flow badge xlabels to drawn nodes (US5 T034)
    _apply_flow_badges(tfdata, myDiagram, cloudGroup)

    # Group-to-group links need every cluster to exist first
    _draw_group_links(tfdata, myDiagram)
    _draw_box_links(tfdata, myDiagram)

    # Add footer with metadata
    _add_footer_node(os.getcwd() if source == "." else source, myDiagram)

    # Add flow legend node if any flows were defined (US5 T036)
    _add_legend_node(tfdata, myDiagram)

    # Create label node for cloud group if it has label metadata
    create_cluster_label_node(cloudGroup)

    # Add cloud group to main canvas
    myDiagram.subgraph(cloudGroup.dot)

    # Generate initial DOT file
    path_to_predot = myDiagram.pre_render()

    if announce_render:
        # Post-process with Graphviz
        click.echo(
            click.style(f"\nRendering Architecture Image...", fg="white", bold=True)
        )

    # Apply label positioning script
    path_to_postdot = _run_gvpr_label_shift(path_to_predot, outfile)
    if EDGE_LABEL_COLORS:
        arrow_labels.color_by_background(path_to_postdot, EDGE_LABEL_COLORS)

    return myDiagram, path_to_predot, path_to_postdot


def generate_dot(
    tfdata: Dict[str, Any],
    outfile: str,
    source: str,
) -> Tuple[str, Set[str], Dict[str, str], Dict[str, str]]:
    """Generate a post-processed DOT string from tfdata.

    Builds the complete Graphviz DOT graph (nodes, clusters, edges, footer),
    runs the gvpr label positioning script, and returns the DOT string along
    with the set of icon file paths referenced in the graph.

    Args:
        tfdata: Terraform data dictionary with graphdict, meta_data, annotations
        outfile: Output filename stem (used for temp DOT files)
        source: Source path or URL for footer attribution

    Returns:
        Tuple of (dot_string, icon_paths, node_id_map, cluster_id_map) where
        dot_string is the post-processed DOT source, icon_paths is a set of
        absolute paths to icon files used, node_id_map maps Graphviz node IDs
        to Terraform addresses and cluster_id_map maps cluster IDs.
    """
    myDiagram, path_to_predot, path_to_postdot = _build_diagram(
        tfdata, outfile, source, outformat="dot", show=False
    )

    # Read the post-processed DOT string
    with open(path_to_postdot, "r", encoding="utf-8") as f:
        dot_string = f.read()

    # Extract icon file paths from DOT string: image="..." and any <img> tag's
    # src, including a fixed-size cell's <IMG SCALE="TRUE" SRC="..."/>
    icon_paths = set(re.findall(r'image="([^"]+)"', dot_string))
    icon_paths.update(
        re.findall(r'<img\b[^>]*?\bsrc="([^"]+)"', dot_string, re.IGNORECASE)
    )

    # Build mapping from Graphviz node ID to Terraform resource address
    # After drawing, meta_data[resource] = {"node": newNode} where resource is
    # the Terraform address and newNode._id is the Graphviz UUID
    node_id_map = {}
    for tf_address, meta_val in tfdata.get("meta_data", {}).items():
        if isinstance(meta_val, dict) and "node" in meta_val:
            node_obj = meta_val["node"]
            if hasattr(node_obj, "_id"):
                node_id_map[node_obj._id] = tf_address

    # Clean up the pre-gvpr temporary DOT file (the post-processed
    # <outfile>.dot is the deliverable and is kept)
    os.remove(path_to_predot)

    # Include cluster ID mapping
    cluster_id_map = tfdata.get("cluster_id_map", {})

    setdiagram(None)
    return dot_string, icon_paths, node_id_map, cluster_id_map


def _embed_icons_as_data_uris(text: str, icon_paths: Set[str]) -> str:
    """Replace local icon file paths in text with base64 data URIs.

    Paths that are not TerraVision's own icon files are left untouched.
    """
    for icon_path in icon_paths:
        if helpers.is_bundled_image(icon_path):
            with open(icon_path, "rb") as f:
                icon_data = f.read()
            ext = os.path.splitext(icon_path)[1].lower()
            mime = {
                ".png": "image/png",
                ".svg": "image/svg+xml",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".gif": "image/gif",
            }.get(ext, "image/png")
            b64 = base64.b64encode(icon_data).decode("ascii")
            data_uri = f"data:{mime};base64,{b64}"
            text = text.replace(icon_path, data_uri)
    return text


def make_svg_portable(svg_path: str) -> None:
    """Rewrite local image references in a rendered SVG file to data URIs.

    Graphviz emits <image xlink:href="/abs/path/icon.png"> entries pointing at
    icon files inside the TerraVision installation, which break when the SVG
    is opened on another machine or served from a docs site. Embedding the
    icons as base64 data URIs makes the SVG self-contained.
    """
    with open(svg_path, "r", encoding="utf-8") as f:
        svg_string = f.read()
    referenced = set(re.findall(r'(?:xlink:href|href)="([^"]+)"', svg_string))
    icon_paths = {p for p in referenced if not p.startswith("data:")}
    svg_string = _embed_icons_as_data_uris(svg_string, icon_paths)
    with open(svg_path, "w", encoding="utf-8") as f:
        f.write(svg_string)


def generate_svg(
    tfdata: Dict[str, Any],
    outfile: str,
    source: str,
) -> Tuple[str, Set[str]]:
    """Generate an SVG string from tfdata using the local Graphviz installation.

    Calls generate_dot() to build the DOT, renders to SVG via Graphviz neato,
    then replaces icon file paths with base64 data URIs in the SVG output.

    Returns:
        Tuple of (svg_string, icon_paths) where svg_string is the rendered SVG
        with all icons embedded as base64 data URIs.
    """
    from graphviz import Source

    dot_string, icon_paths, node_id_map, cluster_id_map = generate_dot(
        tfdata, outfile, source
    )

    # Write DOT (with original file paths) to a temp file, render to SVG
    temp_dot_path = Path.cwd() / f"{outfile}_html_temp.dot"
    with open(temp_dot_path, "w", encoding="utf-8") as f:
        f.write(dot_string)

    dotsource = Source.from_file(
        str(temp_dot_path), engine="neato", directory=Path.cwd()
    )
    svg_path = dotsource.render(
        format="svg", quiet=True, engine="neato", neato_no_op=2, directory=Path.cwd()
    )

    with open(svg_path, "r", encoding="utf-8") as f:
        svg_string = f.read()

    # Clean up temp files
    os.remove(temp_dot_path)
    os.remove(svg_path)

    # Now replace icon file paths with base64 data URIs in the SVG output
    svg_string = _embed_icons_as_data_uris(svg_string, icon_paths)

    return svg_string, icon_paths, node_id_map, cluster_id_map


# The TerraVision logo drawn in every diagram's footer.
_FOOTER_LOGO = (
    Path(__file__).resolve().parents[1]
    / "resource_images"
    / "terravision"
    / "terravision-icon-256.png"
)


def _footer_timestamp() -> str:
    """Return the footer's timestamp: now, or SOURCE_DATE_EPOCH when it is set.

    SOURCE_DATE_EPOCH (https://reproducible-builds.org/specs/source-date-epoch/)
    is seconds since 1970 in UTC, usually the last commit's time. With it,
    drawing the same source twice gives identical files, so a CI job that
    commits the diagram only when it changed does not commit on every run
    (issue #216).

    Raises:
        TerravisionError: When SOURCE_DATE_EPOCH is set but not a whole
            number of seconds, as the specification asks.
    """
    epoch = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if not epoch:
        return str(datetime.datetime.now())
    try:
        moment = datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc)
    except (ValueError, OverflowError, OSError) as e:
        raise helpers.TerravisionError(
            f"SOURCE_DATE_EPOCH must be a whole number of seconds since "
            f"1970-01-01 UTC, not {epoch!r}"
        ) from e
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def _footer_html(generated: str, timestamp: str, source: str) -> str:
    """Graphviz HTML label for the footer: logo and version, then when and from what.

    Rules between the columns and rows reproduce the record footer this
    replaced; the logo sits in the same cell as the version line.
    """

    def esc(text: str) -> str:
        return html.escape(text, quote=True)

    return (
        '<<TABLE BORDER="1" STYLE="ROUNDED" CELLBORDER="0" CELLSPACING="0" '
        'CELLPADDING="18" COLUMNS="*" ROWS="*">'
        '<TR><TD ROWSPAN="2">'
        '<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0" CELLPADDING="0"><TR>'
        '<TD FIXEDSIZE="TRUE" WIDTH="72" HEIGHT="72">'
        f'<IMG SRC="{esc(str(_FOOTER_LOGO))}" SCALE="TRUE"/></TD>'
        f"<TD>  {esc(generated)}</TD>"
        "</TR></TABLE></TD>"
        f"<TD>Timestamp:</TD><TD>{esc(timestamp)}</TD></TR>"
        f"<TR><TD>Source:</TD><TD>{esc(source)}</TD></TR>"
        "</TABLE>>"
    )


def _record_escape(text: str) -> str:
    """Escape text for use inside a Graphviz record label.

    Braces, vertical bars and angle brackets give a record its structure, and
    a backslash starts an escape such as ``\\N`` or ``\\l``. A source path
    containing any of them, such as a Windows path or an unexpanded
    ``${VAR}``, made Graphviz fail with "bad label format" or garbled the
    footer, so each is escaped with a backslash to appear literally.
    """
    return re.sub(r"([{}|<>\\])", r"\\\1", text)


def render_diagram(
    tfdata: Dict[str, Any],
    picshow: bool,
    outfile: str,
    format: str,
    source: str,
) -> None:
    """Main control function for rendering the architecture diagram.

    Orchestrates the entire diagram generation process: creates canvas,
    draws nodes and groups in order, adds footer, and renders final output.

    Args:
        tfdata: Terraform data dictionary with graphdict, meta_data, annotations
        picshow: Whether to automatically open the diagram after generation
        outfile: Output filename without extension
        format: Output format (png, svg, pdf, bmp, drawio)
        source: Source path or URL for footer attribution

    Returns:
        None (generates diagram file as side effect)
    """
    myDiagram, path_to_predot, path_to_postdot = _build_diagram(
        tfdata, outfile, source, outformat=format, show=picshow, announce_render=True
    )

    # Handle draw.io format conversion
    if format == "drawio":
        from modules.xdot_parser import run_xdot, parse_xdot
        from modules.drawio_emitter import emit_drawio, load_shape_map

        # Run Graphviz to get layout coordinates from post-processed DOT
        try:
            json_output = run_xdot(str(path_to_postdot))
            xdot_graph = parse_xdot(json_output)
        except Exception as e:
            click.echo(
                click.style(
                    f"Error: Failed to parse layout data from Graphviz: {e}\n"
                    "Check that Graphviz is installed and supports JSON output.",
                    fg="red",
                )
            )
            sys.exit(1)

        # Load provider-specific shape mapping
        provider = get_primary_provider_or_default(tfdata)
        shape_map = load_shape_map(provider)

        # Emit mxGraph XML
        xml_content = emit_drawio(
            xdot_graph,
            shape_map,
            set(),
            tfdata.get("node_id_map", {}),
            tfdata.get("cluster_id_map", {}),
            provider=provider,
        )

        # Write output
        drawio_output = Path.cwd() / f"{outfile}.drawio"
        with open(drawio_output, "w", encoding="utf-8") as f:
            f.write(xml_content)
        click.echo(f"  Output file: {drawio_output}")

        # Auto-open if --show flag is set. On WSL, click.launch's
        # xdg-open fallback is broken, so route through wslview;
        # everywhere else keep the original click.launch path.
        if picshow:
            if helpers.is_wsl():
                opened = helpers.wsl_open(str(drawio_output))
            else:
                opened = bool(click.launch(str(drawio_output)))
            if not opened:
                # No app associated with .drawio (or wslview missing).
                click.echo(
                    "  No draw.io desktop app found. "
                    "Open https://app.diagrams.net and use File > Open "
                    f"to load {drawio_output}"
                )

        # Clean up temporary files
        os.remove(path_to_predot)
        os.remove(path_to_postdot)
    else:
        # Generate final output file using graphviz
        rendered_file = myDiagram.render()
        if format == "svg":
            # Embed icons as data URIs so the SVG is portable (issue #207)
            make_svg_portable(rendered_file)
        click.echo(f"  Output file: {rendered_file}")
        # Clean up temporary files
        os.remove(path_to_predot)
        os.remove(path_to_postdot)

    click.echo(f"  Completed!")
    setdiagram(None)
