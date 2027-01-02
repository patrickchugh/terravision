"""Rendering cases the recorded drawings do not reach.

Written against the renderers before issue #234 split their long functions,
so they hold both the old and the new code to the same output.
"""

import xml.etree.ElementTree as ET
from collections import Counter

import pytest

from modules import drawing, drawio_emitter, html_renderer
from modules.xdot_parser import XdotCluster, XdotEdge, XdotGraph, XdotNode, parse_xdot
from resource_classes import setcluster, setdiagram
from resource_classes.gcp import GCP


@pytest.fixture
def draw(tmp_path, monkeypatch):
    """Draw a graph; returns (dot text, tfdata after drawing)."""
    monkeypatch.chdir(tmp_path)

    def run(graph, **extra):
        tfdata = {
            "graphdict": graph,
            "meta_data": {node: {} for node in graph},
            "annotations": {},
            "provider_detection": {"primary_provider": "aws", "providers": ["aws"]},
            **extra,
        }
        dot, _, _, _ = drawing.generate_dot(tfdata, "out", "src")
        return dot, tfdata

    yield run
    setdiagram(None)
    setcluster(None)


def _arrows(tfdata):
    """(origin, destination) of every arrow drawn."""
    names = tfdata["node_id_map"]
    return sorted(
        (names[origin], names[end])
        for origin, ends in tfdata["connected_nodes"].items()
        for end in ends
    )


def test_a_circle_draws_each_node_and_arrow_once(draw):
    lam, bucket, table = "aws_lambda_function.a", "aws_s3_bucket.b", "aws_instance.c"
    _, tfdata = draw({lam: [bucket], bucket: [lam, table], table: []})
    assert Counter(tfdata["node_id_map"].values()) == {lam: 1, bucket: 1, table: 1}
    # The arrow back is drawn only when it is marked as a two-way link
    assert _arrows(tfdata) == [(lam, bucket), (bucket, table)]


def test_a_circle_does_not_draw_a_hidden_type(draw):
    lam, bucket = "aws_lambda_function.a", "aws_s3_bucket.b"
    _, tfdata = draw({lam: [bucket], bucket: [lam]}, hidden=["aws_s3_bucket"])
    assert list(tfdata["node_id_map"].values()) == [lam]
    assert _arrows(tfdata) == []


def test_a_two_way_link_is_one_arrow(draw):
    lam, bucket = "aws_lambda_function.a", "aws_s3_bucket.b"
    dot, _ = draw(
        {lam: [bucket], bucket: [lam]},
        bidirectional_edges={frozenset((lam, bucket))},
    )
    assert dot.count("dir=both") == 1


def test_an_auto_grouped_resource_waits_for_its_box(draw):
    lam, bucket = "aws_lambda_function.a", "aws_s3_bucket.b"
    _, tfdata = draw(
        {"aws_group.f": [lam], lam: [bucket], "aws_group.g": [bucket], bucket: []},
        auto_grouped_resources={bucket},
    )
    assert tfdata["deferred_connections"] == [(lam, bucket)]
    assert _arrows(tfdata) == [(lam, bucket)]


def test_other_clouds_are_skipped_with_a_message(draw, capsys):
    _, tfdata = draw({"aws_instance.a": [], "azurerm_key_vault.k": []})
    assert "Skipping 1 resource type(s) from other clouds" in capsys.readouterr().out
    assert list(tfdata["node_id_map"].values()) == ["aws_instance.a"]


def _geometry(xml, value):
    """x and y of the draw.io cell with this text."""
    cell = next(c for c in ET.fromstring(xml).iter("mxCell") if c.get("value") == value)
    geo = cell.find("mxGeometry")
    return float(geo.get("x")), float(geo.get("y"))


@pytest.mark.parametrize(
    "position, x", [("bottom-left", 70.0), ("bottom-right", 290.0), ("bottom", 180.0)]
)
def test_drawio_caption_follows_its_label_position(position, x):
    caption = XdotNode(
        id="cap",
        pos=(0, 0),
        width=1,
        height=1,
        label="Caption",
        attrs={
            "_clusterlabel": "1",
            "_clusterid": "cluster_VPCgroup.1",
            "_labelposition": position,
        },
    )
    graph = XdotGraph(
        bounding_box=(0, 0, 400, 400),
        nodes={"cap": caption},
        clusters={
            "cluster_VPCgroup.1": XdotCluster("cluster_VPCgroup.1", (0, 0, 400, 400))
        },
    )
    xml = drawio_emitter.emit_drawio(graph, {}, set(), {}, {})
    assert _geometry(xml, "Caption") == (x, 320.0)


def test_drawio_leaves_out_an_arrow_with_a_missing_end():
    node = XdotNode(id="aws.compute.EC2.1", pos=(50, 50), width=1, height=1)
    graph = XdotGraph(
        bounding_box=(0, 0, 100, 100),
        nodes={node.id: node},
        edges=[XdotEdge(node.id, "gone"), XdotEdge(node.id, node.id, is_dashed=True)],
    )
    xml = drawio_emitter.emit_drawio(graph, {}, set(), {}, {})
    edges = [c for c in ET.fromstring(xml).iter("mxCell") if c.get("edge")]
    # The arrow left out still uses up a number: cell ids stay the same
    assert [e.get("id") for e in edges] == ["4"]
    assert "dashed=1" in edges[0].get("style")


@pytest.mark.parametrize(
    "record, expected",
    [
        ("", ""),
        ("Only", "<b>Only</b>"),
        ("T|{a|b}", "<b>T</b><br>a<br>b"),
        ("T|{K:|L:}|{1|2}", "<b>T</b><br>K: 1<br>L: 2"),
        (r"T|{K:}|{a\|b\{c}", "<b>T</b><br>K: a|b{c"),
    ],
)
def test_record_to_html(record, expected):
    assert drawio_emitter._convert_record_to_html(record) == expected


def test_parser_skips_unplaced_nodes_and_nests_clusters():
    graph = parse_xdot("""{"objects": [
        {"name": "cluster_a", "nodes": [], "color": "red", "objects": [
            {"name": "rank", "subgraphs": [], "objects": [
                {"name": "cluster_b", "nodes": [], "bb": "1,2,3,4"}]},
            {"_gvid": 1, "name": "unplaced"}]}],
        "edges": [{"tail": 1, "head": 2}]}""")
    assert graph.nodes == {}
    assert graph.clusters["cluster_a"].bb == (0.0, 0.0, 100.0, 100.0)
    assert graph.clusters["cluster_a"].style == {"color": "red"}
    assert graph.clusters["cluster_b"].parent == "cluster_a"
    assert (graph.edges[0].source, graph.edges[0].target) == ("unplaced", "2")


@pytest.mark.parametrize(
    "label, address, expected",
    [
        (
            "Run Service\nMy App",
            "google_x.my-app[0]~1",
            ["<B>Run Service</B>", "My App"],
        ),
        (
            "Load Balancer HTTP",
            "module.a.google_x.http",
            ["<B>Load Balancer</B>", "HTTP"],
        ),
        ("My App", "google_x.my_app", ["<B>My App</B>"]),
        ("Users", "google_x.other", ["<B>Users</B>"]),
        ("Users", "", ["<B>Users</B>"]),
    ],
)
def test_gcp_card_splits_service_from_name(label, address, expected):
    class Canvas:
        def node(self, _id, **attrs):
            self.label = attrs["label"]

    canvas = Canvas()
    setdiagram(canvas)
    setcluster(None)
    try:
        GCP(label, tf_resource_name=address, outer_node=True)
    finally:
        setdiagram(None)
    found = [
        part.split("</FONT>")[0] for part in canvas.label.split('POINT-SIZE="36">')
    ]
    assert found[1:] == expected


def test_code_expressions_skip_malformed_source():
    tfdata = {
        "all_resource": {
            "a.tf": [{"aws_x": {"n": {"v": "${var.a}", "w": 1}, "bad": 1}, "y": 2}, 3],
            "b.tf": "not a list",
            "c.tf": [{"aws_x": {"n": {"v": "${var.later}"}}}],
        },
        "original_metadata": {"aws_x.n[0]~2": {}, "aws_x.none": {}},
    }
    assert html_renderer._code_expressions(tfdata) == {"aws_x.n[0]~2": {"v": "var.a"}}


def test_findings_follow_a_variant_and_a_numbered_copy():
    tfdata = {"provider_detection": {"primary_provider": "aws", "providers": ["aws"]}}
    finding = {"id": "F1", "severity": "HIGH"}
    by_address = {
        "aws_rds_cluster.this": [finding, finding],
        "aws_s3_bucket.b": [finding],
        "aws_sqs_queue.gone": [finding],
    }
    drawn = {"aws_rds_aurora_mysql.this", "aws_s3_bucket.b~1", "aws_s3_bucket.b~2"}
    found = html_renderer._findings_by_drawn_node(
        by_address, html_renderer._drawn_nodes(by_address, drawn, {}, tfdata)
    )
    assert set(found) == {
        "aws_rds_aurora_mysql.this",
        "aws_s3_bucket.b~1",
        "aws_s3_bucket.b~2",
    }
    assert found["aws_s3_bucket.b~1"] == [finding]
