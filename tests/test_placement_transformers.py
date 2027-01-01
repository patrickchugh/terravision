"""Transformers that put resources in boxes from what their attributes say."""

import pytest

from modules.resource_transformers import (
    expand_to_numbered_instances,
    group_by_provider_region,
    place_by_reference,
)

HUB, SPOKE = "azurerm_virtual_network.hub", "azurerm_virtual_network.spoke"
A, B = "azurerm_subnet.a", "azurerm_subnet.b"
NIC = "azurerm_network_interface.nic"
VM = "azurerm_linux_virtual_machine.vm"


def _subnets_in_networks(graph, metadata):
    return place_by_reference(
        {"graphdict": graph, "meta_data": metadata},
        child_patterns=["azurerm_subnet."],
        attribute="virtual_network_name",
        parent_type="azurerm_virtual_network",
        only_parent=True,
    )["graphdict"]


@pytest.mark.parametrize("reference", ["${azurerm_virtual_network.hub.name}", "net-1"])
def test_a_child_goes_in_the_box_its_attribute_names(reference):
    """By expression or by deployed name, and out of any other kind of box."""
    graph = _subnets_in_networks(
        {HUB: [], SPOKE: [], A: [], "azurerm_resource_group.rg": [HUB, A]},
        {HUB: {"name": "net-1"}, A: {"virtual_network_name": reference}},
    )
    assert graph[HUB] == [A]
    assert graph[SPOKE] == []
    assert graph["azurerm_resource_group.rg"] == [HUB]


def test_an_unknown_reference_moves_nothing():
    graph = _subnets_in_networks(
        {HUB: [], A: [], "azurerm_resource_group.rg": [A]},
        {HUB: {"name": "net-1"}, A: {"virtual_network_name": "elsewhere"}},
    )
    assert graph[HUB] == []
    assert graph["azurerm_resource_group.rg"] == [A]


def _vm_beside_its_interfaces(graph, interfaces):
    ids = [f"${{{name}.id}}" for name in interfaces]
    return place_by_reference(
        {"graphdict": graph, "meta_data": {VM: {"network_interface_ids": ids}}},
        child_patterns=["azurerm_linux_virtual_machine."],
        attribute="network_interface_ids",
        parent_type="azurerm_subnet",
        beside_type="azurerm_network_interface",
        shared_parent_type="azurerm_virtual_network",
    )["graphdict"]


def test_a_child_goes_beside_what_it_refers_to():
    graph = _vm_beside_its_interfaces(
        {HUB: [A, B], A: [NIC], B: [], NIC: [], VM: []}, [NIC]
    )
    assert VM in graph[A]
    assert VM not in graph[B] + graph[HUB]


def test_references_into_two_boxes_place_it_in_the_one_above():
    graph = _vm_beside_its_interfaces(
        {HUB: [A, B], A: [NIC], B: [f"{NIC}2"], NIC: [], f"{NIC}2": [], VM: []},
        [NIC, f"{NIC}2"],
    )
    assert VM in graph[HUB]
    assert VM not in graph[A] + graph[B]


def _buckets(default="us-east-1", **options):
    types = {"aws_s3_bucket": {"here": {}, "there": {"provider": "aws.west"}}}
    nodes = [f"aws_s3_bucket.{n}" for n in ("here", "there")]
    tfdata = {
        "graphdict": {n: [] for n in [*nodes, "aws_s3_bucket_versioning.there"]},
        "meta_data": {},
        "all_provider": {
            "main.tf": [
                {"aws": {"region": default}},
                {"aws": {"alias": "west", "region": "us-west-2"}},
            ]
        },
        "all_resource": {"main.tf": [types]},
    }
    graph = group_by_provider_region(
        tfdata, "aws_s3_bucket", "tv_aws_region", **options
    )["graphdict"]
    return {k: v for k, v in graph.items() if k.startswith("tv_aws_region")}


def test_region_boxes_bring_companions_along():
    assert _buckets(companion_types=["aws_s3_bucket_versioning"]) == {
        "tv_aws_region.us-east-1": ["aws_s3_bucket.here"],
        "tv_aws_region.us-west-2": [
            "aws_s3_bucket.there",
            "aws_s3_bucket_versioning.there",
        ],
    }


def test_one_region_needs_no_region_box():
    assert _buckets(default="us-west-2") == {}
    assert _buckets(use_default_region=False) == {}


def test_numbered_children_follow_their_parent():
    """An autoscaling group per subnet, each with its own launch template."""
    group, template = "aws_autoscaling_group.app", "aws_launch_template.app"
    subnets = ["aws_subnet.a", "aws_subnet.b"]
    graph = expand_to_numbered_instances(
        {
            "graphdict": {
                **{s: [group] for s in subnets},
                group: [template],
                template: [],
            },
            "meta_data": {
                group: {"vpc_zone_identifier": [f"${{{s}.id}}" for s in subnets]}
            },
        },
        "aws_autoscaling_group",
        subnet_key="vpc_zone_identifier",
        inherit_connections=False,
        numbered_children=["aws_launch_template"],
    )["graphdict"]
    for number, subnet in enumerate(subnets, start=1):
        assert graph[subnet] == [f"{group}~{number}"]
        assert graph[f"{group}~{number}"] == [f"{template}~{number}"]
    assert group not in graph and template not in graph
