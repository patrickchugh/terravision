"""
GCP provides a set of services for Google Cloud Platform provider.

Icon Resolution (3-tier priority fallback):
1. Unique icons (4-color) - resource_images/gcp/unique/<icon>.png
2. Category icons (2-color) - resource_images/gcp/category/<icon>.png
3. Generic placeholder - resource_images/generic/generic.png

The _load_icon() method in resource_classes/__init__.py handles this fallback
automatically for all GCP resources.

"""

from resource_classes import Node
from typing import Dict, List


def _instance_name(tf_resource_name: str) -> str:
    """The resource's own name in a Terraform address, as pretty_name() shows it.

    Examples:
        google_compute_instance_template.template1 -> Template1
        module.gce-lb-http.google_compute_global_address.my_ip[0]~1 -> My Ip
    """
    # The LAST part after the last dot, without array indices like [0] or
    # ["default"] and numbered suffixes like ~1
    name = tf_resource_name.rsplit(".", 1)[-1].strip()
    name = name.split("[")[0].split("~")[0]
    # Replace both underscores and hyphens with spaces to match pretty_name
    return name.replace("_", " ").replace("-", " ").title()


def _label_lines(label: str, tf_resource_name: str) -> List[str]:
    """A node's label as HTML lines: the service in bold, then the resource's name.

    The Terraform address tells where the name starts. When it does not help,
    the whole label is one bold line.
    """
    # Remove any newlines from label (pretty_name can insert soft breaks)
    label = label.replace("\n", " ")
    if tf_resource_name and "." in tf_resource_name:
        # Case-insensitive, for pretty_name might add/remove words or use acronyms
        # Example: "http" -> "Http" (title) but pretty_name returns "HTTP" (acronym)
        start = label.lower().find(_instance_name(tf_resource_name).lower())
        # An empty service means the name starts the label: nothing to split
        service, name = label[: max(start, 0)].strip(), label[start:].strip()
        if service and name:
            return [f"<B>{service}</B>", name]
    return [f"<B>{label}</B>"]


def _label_html(lines: List[str], fontsize: str) -> str:
    """The text half of a card: a table of left-aligned lines, or one line."""
    if len(lines) == 1:
        return f"""<FONT FACE="Sans-Serif" POINT-SIZE="{fontsize}">{lines[0]}</FONT>"""
    return f"""<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="0" CELLPADDING="0">
      <TR><TD ALIGN="LEFT"><FONT FACE="Sans-Serif" POINT-SIZE="{fontsize}">{lines[0]}</FONT></TD></TR>
      <TR><TD ALIGN="LEFT"><FONT FACE="Sans-Serif" POINT-SIZE="{fontsize}">{lines[1]}</FONT></TD></TR>
    </TABLE>"""


class _GCP(Node):
    _provider = "gcp"
    _icon_dir = (
        "resource_images/gcp/category"  # Default to category icons (2-color fallback)
    )

    fontcolor = "#2d3436"

    def __init__(self, label: str = "", **attrs: Dict):
        """GCP Node with label positioned to the right of icon using HTML table.

        For GCP resources, uses HTML-like labels to create a two-column layout
        with the icon on the left and label text on the right, styled like a record.

        :param label: Node label text
        :param attrs: Additional node attributes
        """
        # Extract custom TerraVision attributes (not passed to graphviz)
        attrs.pop("outer_node", False)

        if not self._icon:
            # Fallback for nodes without icons - use parent's default logic
            super().__init__(label, **attrs)
            return

        # Generate node ID (from parent's _rand_id logic)
        import uuid

        self._id = f"{self._provider}.{self._type}.{self.__class__.__name__}.{uuid.uuid4().hex}"
        self.label = label

        # Get diagram and cluster context (required for all nodes)
        from resource_classes import getdiagram, getcluster

        self._diagram = getdiagram()
        if self._diagram is None:
            raise EnvironmentError("Global resource_classes context not set up")
        self._cluster = getcluster()

        self._attrs = self._card_attrs(label, attrs.get("tf_resource_name", ""))
        # Apply any additional attributes passed in
        self._attrs.update(attrs)

        # Add node to diagram/cluster (only once!)
        if self._cluster:
            self._cluster.node(self._id, **self._attrs)
        else:
            self._diagram.node(self._id, **self._attrs)

    def _card_attrs(self, label: str, tf_resource_name: str) -> Dict[str, str]:
        """Graphviz attributes of the card: its HTML table, size and font."""
        icon_path = self._load_icon()

        # Read user-configurable sizes from drawing module globals
        import modules.drawing as _drawing

        node_fontsize = str(_drawing.DIAGRAM_FONTSIZE or 36)
        icon_size = _drawing.DIAGRAM_ICONSIZE or 200
        icon_dim = str(icon_size)
        table_width = icon_size + 340
        text_table = _label_html(_label_lines(label, tf_resource_name), node_fontsize)

        # All nodes (including outer/auto-annotated icons like Users)
        # render as white rounded cards with a thick black border per
        # Google reference architecture diagrams
        border = "3"
        color_attr = ' COLOR="#000000" BGCOLOR="white" STYLE="ROUNDED"'

        html_label = f"""<
<TABLE BORDER="{border}" CELLBORDER="0" CELLSPACING="0" CELLPADDING="12" WIDTH="{table_width}"{color_attr}>
  <TR>
    <TD FIXEDSIZE="TRUE" WIDTH="{icon_dim}" HEIGHT="{icon_dim}"><IMG SRC="{icon_path}"/></TD>
    <TD ALIGN="LEFT" VALIGN="MIDDLE">{text_table}</TD>
  </TR>
</TABLE>>"""

        return {
            "shape": "plaintext",
            "tf_resource_name": "unknown",
            "width": f"{table_width / 72:.1f}",
            "label": html_label,
            "fontsize": node_fontsize,
            "margin": "0",
            # Canvas defaults set fixedsize=true, but long labels make the
            # HTML table wider than the declared width; the node box must
            # grow with the label or cards overflow their cluster border
            "fixedsize": "false",
        }


class GCP(_GCP):
    _icon_dir = "resource_images/gcp"  # Root GCP icon stays in root
    _icon = "gcp.png"
