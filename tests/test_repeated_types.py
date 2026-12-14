"""Taming repeated resource types (issue #314).

- Many arrows between a box's members and one other end draw as one line.
- Simplified mode shows IAM as counted icons in an IAM box, and collapses
  several shared services of one type into one counted icon.
- A big diagram suggests --simplified.
"""

import pytest

from modules import drawing, graphmaker, helpers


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
    return {"graphdict": graph, "hidden": []}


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
        "aws_iam_role.summary",
        "tv_aws_iam_policy.summary",
    ]
    updates = tfdata["annotations"]["update"]
    assert updates["aws_iam_role.summary"]["label"] == "IAM roles ×2"
    assert updates["tv_aws_iam_policy.summary"]["label"] == "IAM policies ×3"
    assert graph["aws_iam_role.summary"] == []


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
