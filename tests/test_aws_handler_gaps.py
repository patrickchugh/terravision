"""AWS handler behaviour no test project exercises (issues #342, #347)."""

import copy

import pytest

import modules.resource_handlers_aws as aws
from modules.graphmaker import handle_special_resources

CLUSTER = "aws_eks_cluster.main"
GROUP = "aws_eks_node_group.w"


def _tfdata(graph, meta=None, original=None):
    meta = {**{k: {} for k in graph}, **(meta or {})}
    return {
        "node_list": list(graph),
        "graphdict": {k: list(v) for k, v in graph.items()},
        "original_graphdict": copy.deepcopy(graph),
        "meta_data": meta,
        "original_metadata": copy.deepcopy(meta) if original is None else original,
        "provider_detection": {"primary_provider": "aws"},
    }


def _eks(kind, subnets, subnet_ids=None, extra=None, meta=None):
    worker = f"{kind}.w"
    attrs = {"cluster_name": "${aws_eks_cluster.main.name}"}
    if subnet_ids is not None:
        attrs["subnet_ids"] = subnet_ids
    graph = {f"aws_subnet.{s}": [] for s in subnets}
    graph.update({CLUSTER: [worker], worker: [], **(extra or {})})
    tfdata = _tfdata(graph, {worker: attrs, **(meta or {})})
    return handle_special_resources(tfdata)["graphdict"]


@pytest.mark.parametrize("kind", ["aws_eks_node_group", "aws_eks_fargate_profile"])
@pytest.mark.parametrize(
    "others", [["public_a", "public_b"], ["app_a", "app_b"]], ids=["after", "before"]
)
def test_eks_workers_go_only_in_the_subnets_the_code_names(kind, others):
    """Before the first deploy no subnet has an id, and they were drawn in
    every subnet, public ones too. The others' place in the sort order must
    not matter either."""
    refs = ["${aws_subnet.private_a.id}", "${aws_subnet.private_b.id}"]
    graph = _eks(kind, ["private_a", "private_b", *others], refs)
    assert graph["aws_subnet.private_a"] == [f"{kind}.w~1"]
    assert graph["aws_subnet.private_b"] == [f"{kind}.w~2"]
    assert all(graph[f"aws_subnet.{s}"] == [] for s in others)
    assert graph[CLUSTER] == [f"{kind}.w~1", f"{kind}.w~2"]


def test_eks_workers_with_no_subnets_listed_go_in_the_private_ones():
    graph = _eks("aws_eks_node_group", ["private_a", "private_b", "public_a"])
    assert graph["aws_subnet.private_a"] == [f"{GROUP}~1"]
    assert graph["aws_subnet.private_b"] == [f"{GROUP}~2"]
    assert graph["aws_subnet.public_a"] == []


def test_eks_node_group_links_to_the_autoscaling_group_tagged_for_it():
    asg = "aws_autoscaling_group.workers"
    graph = _eks(
        "aws_eks_node_group",
        ["private_a"],
        ["${aws_subnet.private_a.id}"],
        {asg: []},
        {asg: {"tags": {"eks:nodegroup-name": "w"}}},
    )
    assert graph[GROUP] == [asg]


def test_helm_release_links_to_the_cluster():
    release = "helm_release.ingress"
    tfdata = _tfdata({CLUSTER: [], release: []}, {release: {"chart": "ingress-nginx"}})
    assert aws.helm_release_handler(tfdata)["graphdict"][release] == [CLUSTER]


def test_helm_release_without_a_cluster_is_left_alone():
    tfdata = _tfdata({"helm_release.x": []})
    assert aws.helm_release_handler(tfdata)["graphdict"] == {"helm_release.x": []}


def test_regional_nat_gateway_is_drawn_in_a_public_subnet_of_each_zone():
    nat = "aws_nat_gateway.regional"
    zones = {"a": "use1-az1", "b": "use1-az2"}
    subnets = {
        f"aws_subnet.{kind}_{z}": {
            "availability_zone_id": zone,
            "map_public_ip_on_launch": kind == "public",
        }
        for kind in ("private", "public")
        for z, zone in zones.items()
    }
    attrs = {
        "availability_mode": "regional",
        "regional_nat_gateway_address": [
            {"availability_zone_id": zone} for zone in zones.values()
        ],
    }
    graph = {
        nat: ["aws_internet_gateway.igw"],
        "aws_internet_gateway.igw": [],
        "aws_vpc.v": [nat],
        **{s: [] for s in subnets},
    }
    tfdata = _tfdata(graph, {nat: attrs, **subnets})
    aws.place_regional_nat_gateways(tfdata)
    drawn = tfdata["graphdict"]
    assert nat not in drawn
    assert drawn["aws_subnet.public_a"] == [f"{nat}~1"]
    assert drawn["aws_subnet.public_b"] == [f"{nat}~2"]
    assert drawn["aws_subnet.private_a"] == drawn["aws_subnet.private_b"] == []
    assert drawn["aws_vpc.v"] == [f"{nat}~1", f"{nat}~2"]
    assert drawn[f"{nat}~1"] == ["aws_internet_gateway.igw"]


def test_load_balancer_reaches_the_ecs_task_in_its_own_zone():
    """Matched by zone, not by number: each type is numbered on its own."""
    arn = "arn:aws:elasticloadbalancing:eu-west-1:123456789012:targetgroup/t/1"
    graph = {
        "aws_subnet.a": ["aws_alb.elb~1", "aws_fargate.ecs~2"],
        "aws_subnet.b": ["aws_alb.elb~2", "aws_fargate.ecs~1"],
        "aws_alb.elb~1": [],
        "aws_alb.elb~2": [],
        "aws_fargate.ecs~1": [],
        "aws_fargate.ecs~2": [],
    }
    meta = {
        "aws_subnet.a": {"availability_zone": "eu-west-1a"},
        "aws_subnet.b": {"availability_zone": "eu-west-1b"},
        "aws_lb_target_group.t": {"arn": arn},
        "aws_ecs_service.s": {"load_balancer": [{"target_group_arn": arn}]},
    }
    tfdata = _tfdata(graph, meta)
    aws.link_lb_to_ecs_services(tfdata)
    assert tfdata["graphdict"]["aws_alb.elb~1"] == ["aws_fargate.ecs~2"]
    assert tfdata["graphdict"]["aws_alb.elb~2"] == ["aws_fargate.ecs~1"]


def test_placeholder_registry_gives_way_to_the_real_ones():
    placeholder = "aws_ecr_repository.ecr"
    real = ["module.a.aws_ecr_repository.this", "module.b.aws_ecr_repository.this"]
    graph = {"aws_fargate.ecs": [placeholder], placeholder: [], **{r: [] for r in real}}
    tfdata = _tfdata(graph)
    aws._dedupe_placeholder_nodes(tfdata)
    assert placeholder not in tfdata["graphdict"]
    assert tfdata["graphdict"]["aws_fargate.ecs"] == real
