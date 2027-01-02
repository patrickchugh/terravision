"""Every type TerraVision invents reaches users with a tv_ name (issue #255).

A rename in 0.60 covered the variants (aws_fargate) and missed the boxes
(aws_az, aws_group), which are listed elsewhere. This checks each list that
can put a node in a graph, so a new invented type cannot slip through.
"""

import json
from pathlib import Path

import pytest

from modules import annotations, helpers
from modules.config.renamed_types import RENAMED_TYPES
from modules.config_loader import load_config

# Checked against `terraform providers schema -json` (aws 6.75, azurerm 5.16,
# google 8.12), azurerm_app_service_plan being one azurerm 4 removed. Add a
# type here only if Terraform really has it.
REAL_TYPES = {
    "aws_alb",
    "aws_appautoscaling_target",
    "aws_autoscaling_group",
    "aws_bedrockagentcore_workload_identity",
    "aws_cloudwatch_log_group",
    "aws_cognito_identity_pool",
    "aws_customer_gateway",
    "aws_ecr_repository",
    "aws_ecs_cluster",
    "aws_iam_group",
    "aws_internet_gateway",
    "aws_kms_key",
    "aws_security_group",
    "aws_subnet",
    "aws_vpc",
    "azurerm_app_service_plan",
    "azurerm_container_registry",
    "azurerm_linux_virtual_machine",
    "azurerm_resource_group",
    "azurerm_subnet",
    "azurerm_virtual_network",
    "azurerm_windows_virtual_machine",
    "google_compute_firewall",
    "google_compute_instance_group",
    "google_compute_network",
    "google_compute_subnetwork",
    "google_container_cluster",
    "google_container_node_pool",
    "google_container_registry",
    "google_logging_project_sink",
    "google_project",
    "google_storage_bucket",
}


def _drawn_types(provider):
    """Types the config itself can add to a graph: boxes, variants, links."""
    config = load_config(provider)
    upper = provider.upper()
    types = set(getattr(config, f"{upper}_GROUP_NODES"))
    types |= set(getattr(config, f"{upper}_LOGICAL_GROUP_NODES"))
    for variants in getattr(config, f"{upper}_NODE_VARIANTS").values():
        types |= set(variants.get("values", variants).values())
    for entry in getattr(config, f"{upper}_AUTO_ANNOTATIONS"):
        for rule in entry.values():
            links = [x if isinstance(x, str) else next(iter(x)) for x in rule["link"]]
            types |= {link.split(".")[0] for link in links}
    return types


@pytest.mark.parametrize("provider", ["aws", "azure", "gcp"])
def test_types_the_config_adds_are_real_or_tv(provider):
    public = {
        helpers.public_name(f"{t}.x").split(".")[0] for t in _drawn_types(provider)
    }
    invented = {t for t in public if not t.startswith("tv_")} - REAL_TYPES
    assert not invented, f"give these a tv_ name in renamed_types.py: {invented}"


def test_old_names_still_mean_the_same_node():
    for new in ("tv_aws_az.a", "tv_aws_group.shared_services", "tv_azurerm_group.x"):
        old = new[len("tv_") :]
        assert helpers.internal_name(new) == helpers.internal_name(old) == old
        assert helpers.public_name(old) == helpers.public_name(new) == new


def _annotation_file(kind):
    """Every section of an annotation file, naming one type throughout."""
    return {
        "format": "0.1",
        "title": "Orders",
        "add": {f"{kind}.new": {"label": "New"}},
        "connect": {"aws_sqs_queue.q": [{f"{kind}.x": "sends"}, f"{kind}.y~1"]},
        "disconnect": {f"{kind}.x": ["aws_sqs_queue.q"]},
        "remove": [f"module.app.{kind}.x"],
        "update": {f"{kind}*": {"label": "All"}, f"{kind}.a*": {"label": "Some"}},
        "flows": {"f": {"steps": [{f"{kind}.x -> aws_sqs_queue.q": "sends"}]}},
    }


@pytest.mark.parametrize("old", sorted(RENAMED_TYPES))
def test_annotations_of_terraform_take_old_and_new_names(old):
    for kind in (old, RENAMED_TYPES[old]):
        tfdata = {"annotations": _annotation_file(kind)}
        annotations.use_internal_names(tfdata)
        assert tfdata["annotations"] == _annotation_file(old)


@pytest.mark.parametrize("group", ["aws_group", "tv_aws_group"])
def test_a_replay_is_annotated_by_either_name(group, tmp_path):
    from terravision.terravision import compile_tfdata

    notes = tmp_path / "notes.yml"
    notes.write_text(f"format: 0.1\nadd:\n  {group}.mine: {{}}\n")
    source = Path(__file__).parent / "json" / "wordpress-tfdata.json"
    graph = compile_tfdata(str(source), [], "", False, str(notes))["graphdict"]
    assert [node for node in graph if "mine" in node] == ["aws_group.mine"]


def test_expected_graphs_use_public_names():
    folder = Path(__file__).parent / "json"
    for path in folder.glob("*expected*.json"):
        graph = json.loads(path.read_text())
        names = {*graph, *(x for links in graph.values() for x in links)}
        assert {n for n in names if helpers.public_name(n) != n} == set(), path.name
