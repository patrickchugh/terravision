"""A resource's name never stands for one that only starts the same (issue #388).

web is not web_private: an instance was drawn in its neighbour's security
group, and a cluster linked to another role.
"""

import pytest

from modules import graphmaker, helpers, interpreter


@pytest.mark.parametrize(
    "text, name, found",
    [
        ("${aws_subnet.a.id}", "aws_subnet.a", True),
        ("aws_subnet.a[0]~1", "aws_subnet.a", True),
        ("aws_subnet.a_private", "aws_subnet.a", False),
        ("aws_subnet.a-private", "aws_subnet.a", False),
        ("aws_subnet.a_b, aws_subnet.a", "aws_subnet.a", True),
        ("aws_subnet.a[10]", "aws_subnet.a[1]", False),
    ],
)
def test_has_name(text, name, found):
    assert helpers.has_name(text, name) is found


def test_a_reference_matches_its_own_resource_only():
    nodes = ["aws_security_group.web", "aws_security_group.web_private"]
    for name in nodes:
        found = graphmaker._find_matching_resources(f"${{{name}.id}}", nodes, "x.y")
        assert found == [name]


def test_a_name_with_hyphens_is_read_whole():
    nodes = ["aws_security_group.allow", "aws_security_group.allow-strict"]
    reference = "${aws_security_group.allow-strict.id}"
    assert graphmaker._find_matching_resources(reference, nodes, "x.y") == nodes[1:]


def test_only_the_named_security_group_is_numbered():
    groups = ["aws_security_group.web", "aws_security_group.web_private"]
    graph, metadata = {g: [] for g in groups}, {g: {} for g in groups}
    graphmaker._find_associated_node(groups[0], graph, metadata, 2)
    assert metadata == {groups[0]: {"count": 2}, groups[1]: {}}


def test_a_data_source_links_to_the_resource_it_names():
    graph = {"aws_instance.web": [], "aws_instance.web_b": [], "aws_subnet.d": []}
    graphmaker._add_data_source_edge(
        {"graphdict": graph}, "data.aws_subnet.d", "aws_instance.web", {"aws_subnet.d"}
    )
    assert graph["aws_subnet.d"] == ["aws_instance.web"]


def test_a_variable_is_looked_up_by_its_whole_name():
    modules = {"main": {"my_cidr_block": "a"}, "net": {"my_cidr": "b"}}
    assert interpreter._other_module_with("my_cidr", "main", modules) == "net"
    assert interpreter._other_module_with("cidr", "main", modules) is None
