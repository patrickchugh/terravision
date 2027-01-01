"""Pipeline steps in graphmaker, for graphs the recorded fixtures do not hold."""

import pytest

from modules import graphmaker


def _tfdata(graph, meta=None, provider="aws", **extra):
    """tfdata for a graph; nodes without metadata given get an empty dict."""
    return {
        "graphdict": graph,
        "meta_data": {node: {} for node in graph} | (meta or {}),
        "original_metadata": {},
        "node_list": list(graph),
        "hidden": [],
        "provider_detection": {"primary_provider": provider},
        **extra,
    }


def _ordered(graph):
    """The graph with its node order, which decides the drawing."""
    return list(graph.items())


def test_copies_follow_the_position_of_the_subnet_that_names_them():
    tfdata = _tfdata(
        {
            "aws_subnet.a": ["aws_sqs_queue.q"],
            "aws_subnet.b": ["aws_sqs_queue.q"],
            "aws_subnet.c": ["aws_sqs_queue.q"],
            "aws_sqs_queue.q": [],
        },
        {"aws_sqs_queue.q": {"count": 2}},
    )
    assert _ordered(graphmaker.create_multiple_resources(tfdata)["graphdict"]) == [
        ("aws_subnet.a", ["aws_sqs_queue.q~1"]),
        ("aws_subnet.b", ["aws_sqs_queue.q~2"]),
        ("aws_subnet.c", ["aws_sqs_queue.q~1"]),
        ("aws_sqs_queue.q~1", []),
        ("aws_sqs_queue.q~2", []),
    ]


def test_a_count_of_zero_leaves_no_node_and_no_link():
    tfdata = _tfdata(
        {"aws_sns_topic.t": ["aws_sqs_queue.q"], "aws_sqs_queue.q": []},
        {"aws_sqs_queue.q": {"count": '"0"'}},
    )
    graph = graphmaker.create_multiple_resources(tfdata)["graphdict"]
    assert graph == {"aws_sns_topic.t": []}


def test_first_copy_replaces_the_unnumbered_node_it_links_to():
    tfdata = _tfdata(
        {
            "aws_sqs_queue.q": ["aws_x.y~2", "aws_x.y~1"],
            "aws_x.y": ["aws_z.z"],
            "aws_z.z": [],
        }
    )
    tfdata["meta_data"]["aws_sqs_queue.q"] = {"count": 1}
    graphmaker.handle_count_resources(["aws_sqs_queue.q"], tfdata)
    assert _ordered(tfdata["graphdict"]) == [
        ("aws_sqs_queue.q", ["aws_x.y~2", "aws_x.y~1"]),
        ("aws_z.z", []),
        ("aws_sqs_queue.q~1", ["aws_x.y~2", "aws_x.y~1"]),
        ("aws_x.y~2", ["aws_z.z"]),
    ]


def _data_source(kind, name, **values):
    return {
        "mode": "data",
        "type": kind,
        "address": f"data.{kind}.{name}",
        "values": values,
    }


def test_data_source_subnet_gets_a_network_its_resource_and_its_address_range():
    resources = [
        _data_source(
            "aws_subnet", "s", id="subnet-1", vpc_id="vpc-1", cidr_block="10.0.1.0/24"
        ),
        _data_source("aws_lb", "l", id="lb-1", subnets=["other", "subnet-1"]),
    ]
    tfdata = _tfdata(
        {"aws_instance.web": []},
        plandata={"prior_state": {"values": {"root_module": {"resources": resources}}}},
        all_resource={"main.tf": ["${data.aws_subnet.s.id} ${data.aws_lb.l.arn}"]},
        tfgraph={
            "objects": [
                {"_gvid": 0, "name": "data.aws_subnet.s"},
                {"_gvid": 1, "label": "aws_instance.web"},
            ],
            "edges": [{"head": 0, "tail": 1}, {"head": 1, "tail": 0}],
        },
    )
    result = graphmaker.inject_data_source_nodes(tfdata)
    assert result["graphdict"] == {
        "aws_instance.web": ["aws_subnet.s"],
        "aws_subnet.s": ["aws_instance.web", "aws_lb.l"],
        "aws_lb.l": [],
        "aws_vpc.vpc-1": ["aws_subnet.s"],
    }
    assert result["meta_data"]["aws_vpc.vpc-1"]["cidr_block"] == "10.0.0.0/16"


@pytest.mark.parametrize("cidr", ["", "not a range", "10.0.0.0/4"])
def test_synthesized_network_without_a_usable_range_has_none(cidr):
    subnet = _data_source("aws_subnet", "s", vpc_id="vpc-1", cidr_block=cidr)
    tfdata = _tfdata(
        {},
        plandata={"prior_state": {"values": {"root_module": {"resources": [subnet]}}}},
        all_resource={"main.tf": "data.aws_subnet.s"},
    )
    result = graphmaker.inject_data_source_nodes(tfdata)
    assert "cidr_block" not in result["meta_data"]["aws_vpc.vpc-1"]


def test_module_arguments_link_resources_but_not_boxes():
    tfdata = _tfdata(
        {
            "module.app.aws_lambda_function.f": [],
            "module.app.aws_subnet.s": [],
            "module.data.aws_s3_bucket.b": [],
            "module.data.aws_vpc.v": [],
        },
        all_module={
            "main.tf": [
                {
                    "app": {
                        "own": "module.app.aws_subnet.s",
                        "bucket": "module.data.aws_s3_bucket.b module.data.aws_vpc.v",
                    }
                },
                "not a block",
            ],
            "other.tf": "not a list",
        },
    )
    graphmaker.scan_module_relationships(tfdata, tfdata["graphdict"])
    assert {n: links for n, links in tfdata["graphdict"].items() if links} == {
        "module.app.aws_lambda_function.f": ["module.data.aws_s3_bucket.b"]
    }


def test_links_to_a_variant_are_renamed_except_from_shared_services():
    tfdata = _tfdata(
        {
            "aws_group.shared_services": ["aws_db_instance.d"],
            "aws_sqs_queue.q": ["aws_db_instance.d", "aws_sns_topic.t"],
            "aws_sqs_queue.r~1": ["aws_db_instance.d", "aws_sns_topic.t"],
        },
        {"aws_db_instance.d": {"engine": "mysql"}},
    )
    graph = graphmaker.handle_variants(tfdata)["graphdict"]
    assert graph == {
        "aws_group.shared_services": ["aws_db_instance.d"],
        "aws_sqs_queue.q": ["aws_db_instance.d", "aws_sns_topic.t"],
        "aws_sqs_queue.r~1": ["aws_sns_topic.t", "aws_rds_mysql.d"],
    }


def test_links_inside_a_consolidated_node_are_dropped():
    tfdata = _tfdata(
        {
            "aws_lb.one": ["aws_lb_listener.l", "aws_instance.i"],
            "aws_lb_listener.l": ["aws_lb.one"],
            "aws_instance.i": ["aws_lb.one", "aws_lb_listener.l"],
        },
        {n: {"x": 1} for n in ("aws_lb.one", "aws_lb_listener.l", "aws_instance.i")},
    )
    graph = graphmaker.consolidate_nodes(tfdata)["graphdict"]
    assert graph == {"aws_instance.i": ["aws_lb.elb"], "aws_lb.elb": ["aws_instance.i"]}
    assert tfdata["consolidated_into"] == {
        "aws_lb.one": "aws_lb.elb",
        "aws_lb_listener.l": "aws_lb.elb",
    }


def test_another_providers_containers_are_not_boxes():
    """Drawing makes boxes of the main provider's containers only."""
    graph = {
        "azurerm_virtual_network.v": ["azurerm_subnet.s", "azurerm_key_vault.k"],
        "azurerm_subnet.s": ["azurerm_key_vault.k"],
        "azurerm_key_vault.k": [],
    }
    assert graphmaker.innermost_listings(_tfdata(graph)) == graph
    azure = graphmaker.innermost_listings(_tfdata(graph, provider="azure"))
    assert azure["azurerm_virtual_network.v"] == ["azurerm_subnet.s"]


def test_simplified_box_drops_what_a_removed_leaf_links_to():
    tfdata = _tfdata(
        {
            "aws_group.g": ["aws_iam_role.r", "aws_subnet.s", "aws_sqs_queue.q[0]~1"],
            "aws_iam_role.r": ["aws_s3_bucket.b"],
            "aws_subnet.s": ["aws_instance.i[0]~1", "aws_instance.i[1]~2"],
            "aws_sqs_queue.q[0]~1": ["aws_subnet.s"],
            "aws_instance.i[0]~1": [],
            "aws_instance.i[1]~2": [],
            "aws_s3_bucket.b": [],
        }
    )
    graphmaker.simplify_graphdict(tfdata)
    graph = tfdata["graphdict"]
    assert graph["aws_group.g"] == ["aws_instance.i", "aws_sqs_queue.q"]
    assert graph["aws_sqs_queue.q"] == ["aws_instance.i"]
    assert "aws_subnet.s" not in graph
