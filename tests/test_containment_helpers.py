"""What a node is inside, and what it connects to (issue #247)."""

import pytest

from modules import helpers

GRAPH = {
    "aws_vpc.main": ["aws_subnet.a", "aws_subnet.a_private"],
    "aws_subnet.a": ["aws_instance.web"],
    "aws_subnet.a_private": ["aws_instance.web", "aws_db_instance.db"],
    "aws_instance.web": ["aws_db_instance.db", "aws_s3_bucket.b"],
    "aws_db_instance.db": [],
    "aws_s3_bucket.b": ["aws_subnet.a"],
}


@pytest.mark.parametrize(
    "node, expected",
    [
        ("aws_subnet.a", True),
        ("module.net.aws_vpc.main", True),
        ('module.net["x"].aws_subnet.a[0]~1', True),
        ("aws_az.zone~2", True),
        ("aws_group.mine", True),
        ("azurerm_group.mine", True),
        ("azurerm_virtual_network.v", True),
        ("google_compute_subnetwork.s", True),
        ("tv_gcp_logical_group.mine", True),
        ("aws_instance.web", False),
        ("aws_subnet_group.g", False),
        ("aws_db_subnet_group.g", False),
    ],
)
def test_is_group(node, expected):
    assert helpers.is_group(node) is expected


def test_containers_match_whole_names():
    assert helpers.containers_of(GRAPH, "aws_subnet.a") == ["aws_vpc.main"]
    assert helpers.containers_of(GRAPH, "aws_instance.web") == [
        "aws_subnet.a",
        "aws_subnet.a_private",
    ]
    assert helpers.containers_of(GRAPH, "aws_s3_bucket.b") == []


def test_parent_is_the_one_container():
    assert helpers.parent_of(GRAPH, "aws_db_instance.db") == "aws_subnet.a_private"
    assert helpers.parent_of(GRAPH, "aws_vpc.main") is None
    with pytest.raises(ValueError, match="more than one group"):
        helpers.parent_of(GRAPH, "aws_instance.web")


def test_children_and_connections_are_kept_apart():
    assert helpers.children_of(GRAPH, "aws_subnet.a") == ["aws_instance.web"]
    assert helpers.children_of(GRAPH, "aws_instance.web") == []
    assert helpers.connections_of(GRAPH, "aws_instance.web") == [
        "aws_db_instance.db",
        "aws_s3_bucket.b",
    ]
    assert helpers.connections_of(GRAPH, "aws_subnet.a") == []
    assert helpers.connections_of(GRAPH, "aws_s3_bucket.b") == []
