"""The Azure logo sits in the bottom left corner of the whole drawing.

It used to hang from the resource group, above an Internet card drawn lower.
"""

import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "shiftLabel.gvpr"
LOGO_HALF_WIDTH, LOGO_UP, LOGO_DOWN = 245, 40, 36


def _logo(cards):
    """Where the script puts the logo, given (x, y) of 200 x 200 point cards.

    The cloud holds one box, from (100, 1000) to (900, 1900).
    """
    nodes = "".join(
        f'c{i} [pos="{x},{y}", width="2.7778", height="2.7778"];'
        for i, (x, y) in enumerate(cards)
    )
    dot = f"""digraph {{
      bb="0,0,2000,2000"; lp="10,10";
      subgraph cluster_cloud {{ bb="70,970,930,1930"; _cloudgroup="1";
        subgraph cluster_rg {{ bb="100,1000,900,1900";
          app [pos="500,1500", width="2.7778", height="2.7778"]; }} }}
      _label [pos="0,0!", width="6.9", height="3.9", _clusterlabel="1",
        _clusterid="cluster_cloud", _clustertype="AZUREGroup",
        _labelposition="bottom-left"];
      {nodes} }}"""
    out = subprocess.run(
        ["gvpr", "-c", "-q", "-f", str(SCRIPT)],
        input=dot,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    label = re.search(r"_label\s*\[(.*?)\];", out, re.S).group(1)
    return [float(n) for n in re.search(r'pos="([-\d.]+),([-\d.]+)', label).groups()]


def test_below_the_box_when_the_box_is_lowest():
    x, y = _logo([])
    assert y + LOGO_UP < 1000
    assert y + LOGO_UP > 900


@pytest.mark.parametrize("foot", [800, 200])
def test_level_with_the_foot_of_a_lower_card_to_the_right(foot):
    x, y = _logo([(1500, foot + 100)])
    assert y - LOGO_DOWN == pytest.approx(foot, abs=1)


def test_under_a_card_that_stands_where_the_logo_goes():
    x, y = _logo([(200, 700)])
    assert y + LOGO_UP < 600


def test_as_far_left_as_the_leftmost_card():
    x, y = _logo([(-900, 1500)])
    assert x - LOGO_HALF_WIDTH == pytest.approx(-1000, abs=1)
