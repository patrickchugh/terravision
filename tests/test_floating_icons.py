"""An icon outside every box keeps its arrows to and from shared services.

They are left out otherwise, as the Shared Services box stands for them. A
lone secret, or Application Insights in a resource group, then floated with
no arrow at all.
"""

import pytest

from modules import drawing


def _tfdata(graph, provider):
    return {
        "graphdict": graph,
        "meta_data": {node: {} for node in graph},
        "hidden": [],
        "provider_detection": {"primary_provider": provider},
    }


@pytest.fixture
def floating():
    def run(provider, graph):
        tfdata = _tfdata(graph, provider)
        drawing._use_provider_constants(tfdata)
        return drawing._floating_icons(tfdata)

    return run


@pytest.mark.parametrize(
    "provider, user, shared, outermost",
    [
        ("aws", "aws_lambda_function.f", "aws_cloudwatch_log_group.l", "aws_account.a"),
        (
            "azure",
            "azurerm_linux_function_app.f",
            "azurerm_key_vault.k",
            "azurerm_resource_group.r",
        ),
        (
            "gcp",
            "google_cloud_run_v2_service.s",
            "google_secret_manager_secret.s",
            "google_project.p",
        ),
    ],
)
def test_a_lone_shared_service_keeps_its_arrows(
    floating, provider, user, shared, outermost
):
    assert shared in floating(provider, {user: [shared], shared: []})
    held = {outermost: [user, shared], user: [shared], shared: []}
    assert shared in floating(provider, held)


def test_icons_in_a_box_do_not_float(floating):
    graph = {
        "aws_group.shared_services": ["aws_kms_key.k", "aws_ecr_repository.r"],
        "aws_kms_key.k": ["aws_s3_bucket.only_the_key"],
        "aws_ecr_repository.r": [],
        "aws_s3_bucket.only_the_key": [],
        "aws_lambda_function.f": ["aws_kms_key.k", "aws_s3_bucket.b"],
        "aws_s3_bucket.b": [],
    }
    assert {n for n in floating("aws", graph) if "aws_group" not in n} == {
        "aws_s3_bucket.only_the_key"
    }


def test_either_end_can_be_on_the_always_draw_list(floating):
    """Issue #390: an arrow from a shared service was always left out."""
    floating("aws", {})
    assert drawing.ok_to_connect("aws_eip", "aws_nlb")
    assert drawing.ok_to_connect("aws_nlb", "aws_eip")
    assert not drawing.ok_to_connect("aws_eip", "aws_instance")
