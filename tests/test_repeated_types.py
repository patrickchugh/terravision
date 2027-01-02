"""Taming repeated resource types (issue #314).

- Many arrows between a box's members and one other end draw as one line.
- Simplified mode shows IAM as counted icons in an IAM box, and collapses
  several shared services of one type into one counted icon.
- A big diagram suggests --simplified.
"""

import pytest

from modules import annotations, drawing, graphmaker, helpers
from modules.config.resource_handler_configs_aws import (
    RESOURCE_HANDLER_CONFIGS as AWS_CONFIGS,
)
from modules.config.resource_handler_configs_azure import (
    RESOURCE_HANDLER_CONFIGS as AZURE_CONFIGS,
)
from modules.config.resource_handler_configs_gcp import (
    RESOURCE_HANDLER_CONFIGS as GCP_CONFIGS,
)
from modules.resource_transformers import apply_transformation_pipeline


@pytest.fixture
def boxes(monkeypatch):
    monkeypatch.setattr(drawing, "LOGICAL_GROUP_NODES", ["aws_group"])
    monkeypatch.setattr(drawing, "GROUP_NODES", ["aws_group", "aws_vpc", "aws_subnet"])


def _roles_and_functions(n):
    graph = {
        "aws_group.iam": [f"aws_iam_role.r{i}" for i in range(n)],
        "aws_group.aws_lambda_function": [
            f"aws_lambda_function.f{i}" for i in range(n)
        ],
    }
    for i in range(n):
        graph[f"aws_iam_role.r{i}"] = [f"aws_lambda_function.f{i}"]
        graph[f"aws_lambda_function.f{i}"] = ["aws_dynamodb_table.orders"]
    graph["aws_dynamodb_table.orders"] = []
    graph["aws_lambda_function.f0"].append("aws_sqs_queue.jobs")
    graph["aws_sqs_queue.jobs"] = []
    return {"graphdict": graph, "hidden": [], "meta_data": {}}


def test_many_arrows_between_boxes_become_one_line(boxes):
    tfdata = _roles_and_functions(4)
    drawing._plan_box_links(tfdata)
    assert ("aws_group.iam", "aws_group.aws_lambda_function", 4) in tfdata["box_links"]
    assert drawing._in_box_link(tfdata, "aws_iam_role.r2", "aws_lambda_function.f2")


def test_many_arrows_from_a_box_to_one_resource_become_one_line(boxes):
    tfdata = _roles_and_functions(4)
    drawing._plan_box_links(tfdata)
    assert (
        "aws_group.aws_lambda_function",
        "aws_dynamodb_table.orders",
        4,
    ) in tfdata["box_links"]
    # A single arrow to something else is drawn as before
    assert not drawing._in_box_link(
        tfdata, "aws_lambda_function.f0", "aws_sqs_queue.jobs"
    )


def test_a_few_arrows_stay_as_they_are(boxes):
    tfdata = _roles_and_functions(2)
    drawing._plan_box_links(tfdata)
    assert tfdata["box_links"] == []


@pytest.mark.parametrize("marked", ["label", "step"])
def test_an_arrow_with_a_label_or_a_step_keeps_its_own_line(boxes, marked):
    """One line for the whole box cannot show them: they used to vanish."""
    tfdata = _roles_and_functions(4)
    arrow = ("aws_lambda_function.f1", "aws_dynamodb_table.orders")
    if marked == "label":
        tfdata["meta_data"][arrow[0]] = {"edge_labels": [{arrow[1]: "Saves order"}]}
    else:
        tfdata["flow_edge_steps"] = {arrow: [1]}
    drawing._plan_box_links(tfdata)
    assert not drawing._in_box_link(tfdata, *arrow)
    # The other three are still one line
    assert ("aws_group.aws_lambda_function", arrow[1], 3) in tfdata["box_links"]


def _simplify(graph):
    tfdata = {"graphdict": graph, "provider_detection": {"primary_provider": "aws"}}
    graphmaker.simplify_graphdict(tfdata)
    return tfdata


def test_simplified_mode_counts_iam_in_its_own_box():
    tfdata = _simplify(
        {
            "aws_lambda_function.a": ["aws_iam_role.a"],
            "aws_lambda_function.b": ["aws_iam_role.b"],
            "aws_iam_role.a": ["aws_iam_role_policy.a"],
            "aws_iam_role.b": ["aws_iam_role_policy.b", "aws_iam_policy.shared"],
            "aws_iam_role_policy.a": ["aws_dynamodb_table.t"],
            "aws_iam_role_policy.b": [],
            "aws_iam_policy.shared": [],
            "aws_dynamodb_table.t": [],
        }
    )
    graph = tfdata["graphdict"]
    assert sorted(graph["aws_group.iam"]) == [
        "aws_iam_policy.summary",
        "aws_iam_role.summary",
    ]
    updates = tfdata["annotations"]["update"]
    assert updates["aws_iam_role.summary"]["label"] == "IAM roles ×2"
    assert updates["aws_iam_policy.summary"]["label"] == "IAM policies ×3"
    # Roles link to their policies and to the resources that use them
    assert sorted(graph["aws_iam_role.summary"]) == [
        "aws_iam_policy.summary",
        "aws_lambda_function.a",
        "aws_lambda_function.b",
    ]
    assert graph["aws_iam_policy.summary"] == []


def test_simplified_mode_collapses_shared_services_of_one_type():
    tfdata = _simplify(
        {
            "aws_group.shared_services": [
                'aws_ecr_repository.app["web"]',
                'aws_ecr_repository.app["api"]',
                "aws_ssm_parameter.config",
            ],
            "aws_fargate.web": ['aws_ecr_repository.app["web"]'],
            'aws_ecr_repository.app["web"]': [],
            'aws_ecr_repository.app["api"]': [],
            "aws_ssm_parameter.config": [],
        }
    )
    graph = tfdata["graphdict"]
    assert sorted(graph["aws_group.shared_services"]) == [
        "aws_ecr_repository.summary",
        "aws_ssm_parameter.config",
    ]
    assert graph["aws_fargate.web"] == ["aws_ecr_repository.summary"]
    label = tfdata["annotations"]["update"]["aws_ecr_repository.summary"]["label"]
    assert label.endswith("×2")


def test_big_diagrams_suggest_simplified():
    small = {"graphdict": {f"aws_s3_bucket.b{i}": [] for i in range(10)}}
    big = {"graphdict": {f"aws_s3_bucket.b{i}": [] for i in range(80)}}
    for tfdata in (small, big):
        tfdata["provider_detection"] = {"primary_provider": "aws"}
    assert helpers.simplify_tip(small) == ""
    assert "--simplified" in helpers.simplify_tip(big)
    assert "80 resources" in helpers.simplify_tip(big)


# The full diagram never drops resources (constitution IV, QR-007)


def _aws(graph):
    return {
        "graphdict": graph,
        "meta_data": {},
        "hidden": [],
        "provider_detection": {"primary_provider": "aws"},
    }


def _group(tfdata):
    from modules import resource_transformers

    return resource_transformers.auto_group_by_type(
        tfdata, ["aws_lambda_function"], threshold=3, any_type_minimum=10
    )["graphdict"]


def test_any_type_with_ten_or_more_gets_its_own_box():
    graph = {f"aws_instance.web{i}": [] for i in range(10)}
    graph.update({f"aws_ecs_task_definition.t{i}": [] for i in range(9)})
    graph = _group(_aws(graph))
    assert len(graph["aws_group.aws_instance"]) == 10
    # Nine is below the threshold: drawn as before
    assert "aws_group.aws_ecs_task_definition" not in graph
    # Nothing is removed
    assert all(f"aws_instance.web{i}" in graph for i in range(10))


def test_resources_in_a_network_box_stay_in_it():
    graph = {f"aws_instance.web{i}": [] for i in range(12)}
    graph["aws_subnet.private"] = ["aws_instance.web0", "aws_instance.web1"]
    graph["aws_lambda_function.door"] = []
    graph["aws_vpc.main"] = ["aws_subnet.private", "aws_lambda_function.door"]
    graph.update({f"aws_lambda_function.f{i}": [] for i in range(3)})
    graph = _group(_aws(graph))
    assert graph["aws_subnet.private"] == ["aws_instance.web0", "aws_instance.web1"]
    assert len(graph["aws_group.aws_instance"]) == 10
    # One Lambda in the VPC does not pull the Lambda box into it
    assert "aws_lambda_function.door" in graph["aws_vpc.main"]
    assert "aws_group.aws_lambda_function" not in graph["aws_vpc.main"]
    assert "aws_lambda_function.door" not in graph["aws_group.aws_lambda_function"]


def test_iam_policies_are_drawn_in_the_full_diagram():
    from modules.config import cloud_config_aws

    for resource_type in (
        "aws_iam_policy",
        "aws_iam_role_policy",
        "aws_iam_role_policy_attachment",
        "aws_iam_policy_attachment",
    ):
        assert resource_type not in cloud_config_aws.AWS_HIDE_NODES
        assert resource_type in cloud_config_aws.AWS_SIMPLIFIED_REMOVE_NODES


def test_simplified_mode_links_compute_to_the_internet_gateway():
    tfdata = _simplify(
        {
            "aws_vpc.phone": ["aws_internet_gateway.igw", "aws_subnet.public"],
            "aws_subnet.public": ["aws_lambda_function.door"],
            "aws_internet_gateway.igw": ["tv_aws_internet.internet"],
            "aws_lambda_function.door": [],
            "aws_lambda_function.elsewhere": [],
            "tv_aws_internet.internet": [],
        }
    )
    graph = tfdata["graphdict"]
    assert graph["aws_lambda_function.door"] == ["aws_internet_gateway.igw"]
    assert graph["aws_lambda_function.elsewhere"] == []


def test_simplified_mode_leaves_nat_networks_to_the_nat_gateway():
    tfdata = _simplify(
        {
            "aws_vpc.main": [
                "aws_internet_gateway.igw",
                "aws_subnet.public",
                "aws_subnet.private",
            ],
            "aws_subnet.public": ["aws_nat_gateway.nat"],
            "aws_subnet.private": ["aws_instance.app"],
            "aws_nat_gateway.nat": [],
            "aws_internet_gateway.igw": [],
            "aws_instance.app": [],
        }
    )
    assert tfdata["graphdict"]["aws_instance.app"] == ["aws_nat_gateway.nat"]


def test_a_resource_pointing_at_its_subnet_is_inside_it():
    """Before reverse_relations a resource still points at its subnet."""
    graph = {f"aws_instance.web{i}": [] for i in range(10)}
    graph["aws_instance.web0"] = ["aws_subnet.private"]
    graph["aws_subnet.private"] = []
    graph = _group(_aws(graph))
    # Nine left outside a box: below the threshold, so no box at all
    assert "aws_group.aws_instance" not in graph


def test_repeated_types_are_boxed_after_resources_are_placed():
    graph = {f"aws_sqs_queue.q{i}": [] for i in range(10)}
    graph["aws_subnet.a"] = []
    tfdata = graphmaker.group_repeated_types(_aws(graph))
    assert len(tfdata["graphdict"]["aws_group.aws_sqs_queue"]) == 10


@pytest.mark.parametrize("count,boxed", [(1, False), (2, True)])
@pytest.mark.parametrize(
    "configs,resource_type,box",
    [
        (AWS_CONFIGS["aws_"], "aws_iam_role", "aws_group.iam_roles"),
        (AWS_CONFIGS["aws_"], "aws_iam_policy", "aws_group.iam_policies"),
        (
            AZURE_CONFIGS["azurerm_"],
            "azurerm_storage_account",
            "azurerm_group.shared_services",
        ),
        (
            GCP_CONFIGS["google_"],
            "google_secret_manager_secret",
            "tv_gcp_logical_group.shared_services",
        ),
        (
            GCP_CONFIGS["google_compute_global_forwarding_rule"],
            "google_compute_url_map",
            "tv_gcp_load_balancer.http_load_balancer",
        ),
    ],
)
def test_a_group_box_needs_two(configs, resource_type, box, count, boxed):
    """A box around a single icon only adds clutter, on any cloud."""
    nodes = [f"{resource_type}.r{i}" for i in range(count)]
    graph = apply_transformation_pipeline(
        {"graphdict": {n: [] for n in nodes}, "meta_data": {}},
        configs["transformations"],
    )["graphdict"]
    assert graph.get(box) == (nodes if boxed else None)
    assert set(nodes) <= set(graph)


def test_the_iam_icon_on_its_own_is_drawn_without_a_box():
    graph = apply_transformation_pipeline(
        {"graphdict": {"aws_s3_bucket.b": []}, "meta_data": {}},
        AWS_CONFIGS["aws_"]["transformations"],
    )["graphdict"]
    assert graph == {"aws_s3_bucket.b": [], "tv_aws_iam.iam": []}


@pytest.mark.parametrize("name", ["tv_aws_iam.iam", "aws_iam_group.of_services"])
def test_the_iam_icon_can_be_removed_by_its_new_or_old_name(name):
    tfdata = {
        "graphdict": {"aws_s3_bucket.b": []},
        "meta_data": {},
        "annotations": {"remove": [name]},
    }
    graph = apply_transformation_pipeline(
        annotations.use_internal_names(tfdata), AWS_CONFIGS["aws_"]["transformations"]
    )["graphdict"]
    assert graph == {"aws_s3_bucket.b": []}


def test_an_automatic_group_left_with_one_member_loses_its_box():
    """The other member went to a group of the user's own."""
    graph = {
        "aws_group.mine": ["aws_kms_key.a", "aws_sqs_queue.q"],
        "aws_group.shared_services": ["aws_kms_key.a", "aws_kms_key.b"],
        **{n: [] for n in ("aws_kms_key.a", "aws_kms_key.b", "aws_sqs_queue.q")},
    }
    tfdata = {**_aws(graph), "annotations": {"add": {"aws_group.mine": {}}}}
    result = graphmaker.place_annotation_groups(tfdata)["graphdict"]
    assert "aws_group.shared_services" not in result
    assert "aws_kms_key.b" in result
    assert result["aws_group.mine"] == ["aws_kms_key.a", "aws_sqs_queue.q"]
