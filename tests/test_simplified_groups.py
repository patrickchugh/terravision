"""Boxes in simplified mode keep only their own members (issue #318).

Simplified mode removes IAM roles and policies and bridges links through
them. A box of role policies (auto-grouped at three or more) used to fill up
with whatever the policies grant access to.
"""

from modules import graphmaker


def _simplify(graph):
    tfdata = {"graphdict": graph, "provider_detection": {"primary_provider": "aws"}}
    graphmaker.simplify_graphdict(tfdata)
    return tfdata["graphdict"]


def test_a_box_of_removed_leaves_does_not_take_their_links():
    graph = _simplify(
        {
            "aws_group.iam_role_policy": [
                "aws_iam_role_policy.read",
                "aws_iam_role_policy.store",
                "aws_iam_role_policy.web",
            ],
            "aws_iam_role_policy.read": ["aws_bedrockagent_knowledge_base.docs"],
            "aws_iam_role_policy.store": ["aws_sqs_queue.sync"],
            "aws_iam_role_policy.web": ["aws_bedrockagentcore_code_interpreter.box"],
            "aws_lambda_function.read": ["aws_iam_role.read"],
            "aws_iam_role.read": ["aws_iam_role_policy.read"],
            "aws_bedrockagent_knowledge_base.docs": [],
            "aws_sqs_queue.sync": [],
            "aws_bedrockagentcore_code_interpreter.box": [],
        }
    )
    # The emptied box is gone; links through the removed IAM chain remain
    assert "aws_group.iam_role_policy" not in graph
    assert not any("aws_group.iam_role_policy" in v for v in graph.values())
    assert graph["aws_lambda_function.read"] == ["aws_bedrockagent_knowledge_base.docs"]


def test_a_box_still_takes_the_contents_of_a_removed_box():
    graph = _simplify(
        {
            "aws_autoscaling_group.web": ["aws_security_group.web"],
            "aws_security_group.web": ["aws_instance.web"],
            "aws_instance.web": [],
        }
    )
    assert graph["aws_autoscaling_group.web"] == ["aws_instance.web"]


def test_flow_still_bridges_through_removed_leaves():
    graph = _simplify(
        {
            "aws_lambda_function.api": ["aws_iam_role.api"],
            "aws_iam_role.api": ["aws_dynamodb_table.orders"],
            "aws_dynamodb_table.orders": [],
        }
    )
    assert graph["aws_lambda_function.api"] == ["aws_dynamodb_table.orders"]


def test_two_resources_named_in_one_policy_are_not_joined():
    """The role's user reaches both; they do not reach each other (issue #394)."""
    graph = _simplify(
        {
            "aws_lambda_function.copy": ["aws_iam_role.copy"],
            "aws_iam_role.copy": ["aws_iam_role_policy.copy"],
            "aws_iam_role_policy.copy": ["aws_s3_bucket.a", "aws_s3_bucket.b"],
            "aws_s3_bucket.a": ["aws_iam_role_policy.copy"],
            "aws_s3_bucket.b": ["aws_iam_role_policy.copy"],
        }
    )
    assert graph["aws_lambda_function.copy"] == ["aws_s3_bucket.a", "aws_s3_bucket.b"]
    assert graph["aws_s3_bucket.a"] == graph["aws_s3_bucket.b"] == []


def test_a_user_still_reaches_what_its_policy_names():
    graph = _simplify(
        {
            "aws_iam_user.ci": ["aws_iam_policy.deploy"],
            "aws_iam_policy.deploy": ["aws_s3_bucket.site"],
            "aws_s3_bucket.site": ["aws_iam_policy.deploy"],
        }
    )
    assert graph["aws_iam_user.ci"] == ["aws_s3_bucket.site"]
