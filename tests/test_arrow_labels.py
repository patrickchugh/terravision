"""Google Cloud's arrow labels have no white ground: each is coloured by the
box it lies on, and moved off a box's edge where it would be hard to read."""

import json
import re

import pytest
import yaml
from click.testing import CliRunner

from modules import arrow_labels
from modules.arrow_labels import Box, Label, Scene
from terravision.terravision import cli

BLUE, WHITE, DARK_BLUE = "#1A73E8", "#FFFFFF", "#174EA6"
CHOICES = [WHITE, DARK_BLUE]


def _draw(tmp_path, monkeypatch, graph, labels):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "g.tvg.json").write_text(json.dumps(graph))
    notes = {"format": "0.3", "connect": labels}
    (tmp_path / "a.yml").write_text(yaml.safe_dump(notes))
    arguments = ["draw", "--source", "g.tvg.json", "--annotate", "a.yml"]
    arguments += ["--format", "dot", "--outfile", str(tmp_path / "out")]
    result = CliRunner().invoke(cli, arguments, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return next(tmp_path.glob("out*.dot")).read_text()


def _colors(dot, text):
    return re.findall(rf'COLOR="([^"]*)">{re.escape(text)}</FONT>', dot)


def test_labels_read_on_the_blue_and_on_white_without_a_ground(tmp_path, monkeypatch):
    graph = {
        "google_cloud_run_v2_service.api": ["google_pubsub_topic.orders"],
        "google_pubsub_topic.orders": [],
        "tv_gcp_region.us_central1": [
            "google_compute_router.r",
            "google_compute_router_nat.n",
        ],
        "google_compute_router.r": ["google_compute_router_nat.n"],
        "google_compute_router_nat.n": [],
    }
    labels = {
        "google_cloud_run_v2_service.api": [
            {"google_pubsub_topic.orders": "Publishes <orders>"}
        ],
        "google_compute_router.r": [{"google_compute_router_nat.n": "Outbound only"}],
    }
    dot = _draw(tmp_path, monkeypatch, graph, labels)
    assert _colors(dot, "Publishes &lt;orders&gt;") == [WHITE]
    assert _colors(dot, "Outbound only") == [DARK_BLUE]
    assert "<TD BGCOLOR=" not in dot
    assert arrow_labels._MARK not in dot


def test_aws_labels_keep_their_white_ground(tmp_path, monkeypatch):
    graph = {"aws_lambda_function.f": ["aws_sqs_queue.q"], "aws_sqs_queue.q": []}
    labels = {"aws_lambda_function.f": [{"aws_sqs_queue.q": "Sends"}]}
    dot = _draw(tmp_path, monkeypatch, graph, labels)
    assert re.search(r'<TD BGCOLOR="white"><FONT [^>]*>Sends</FONT>', dot)


@pytest.mark.parametrize(
    "wanted, ground, expected",
    [
        ("#D93025", WHITE, "#D93025"),  # a red flow on white
        ("#D93025", BLUE, WHITE),  # and where it vanishes on the blue
        ("#FFD600", BLUE, "#FFD600"),
        ("#FFD600", WHITE, DARK_BLUE),
        ("#5b9bd5", "#E8F4EB", DARK_BLUE),
        ("red", BLUE, WHITE),  # a colour name cannot be measured
    ],
)
def test_a_label_keeps_its_flows_colour_only_where_it_reads(wanted, ground, expected):
    assert arrow_labels.readable_color(wanted, ground, CHOICES) == expected


def _scene(**parts):
    empty = {"grounds": [], "boxes": [], "cards": [], "texts": [], "arrows": {}}
    return Scene(**{**empty, **parts})


def test_a_label_across_a_boxs_side_changes_colour_there():
    scene = _scene(grounds=[(Box(0, 0, 100, 100), BLUE)])
    runs = arrow_labels._runs("aaaabbbb", Box(60, 40, 140, 60), "x", scene, CHOICES)
    assert runs == [[WHITE, "aaaa"], [DARK_BLUE, "bbbb"]]


def test_a_label_moves_along_its_arrow_off_a_boxs_edge():
    arrow = [((210.0, -300.0), (210.0, 300.0))]
    text = Box(100, -10, 205, 15)
    scene = _scene(boxes=[Box(0, 0, 400, 400)], arrows={"m": arrow})
    dx, dy = arrow_labels._place({"m": Label(text, text, arrow)}, scene)["m"]
    moved = text.moved(dx, dy)
    assert dx == 0
    assert moved.bottom > 0 or moved.top < 0
    assert abs(dy) <= 24, "no further than it needs"


def test_a_label_that_reads_well_stays_where_it_is():
    arrow = [((210.0, -300.0), (210.0, 300.0))]
    text = Box(100, 50, 205, 75)
    scene = _scene(boxes=[Box(0, 0, 400, 400)], arrows={"m": arrow})
    assert arrow_labels._place({"m": Label(text, text, arrow)}, scene) == {}


def test_two_labels_do_not_move_onto_each_other():
    arrow = [((210.0, -300.0), (210.0, 300.0))]
    one, two = Box(100, -10, 205, 15), Box(100, -12, 205, 13)
    labels = {"a": Label(one, one, arrow), "b": Label(two, two, arrow)}
    moves = arrow_labels._place(labels, _scene(boxes=[Box(0, 0, 400, 400)]))
    at = [labels[m].whole.moved(*moves.get(m, (0, 0))) for m in labels]
    assert not at[0].meets(at[1])
