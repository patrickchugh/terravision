"""Cloud NAT and Data Firehose arrows (issues #391 and #392)."""

import copy
import json
from pathlib import Path

import pytest

from modules import graphmaker, helpers
from modules.config.cloud_config_gcp import GCP_NAT_LABEL
from modules.resource_handlers_gcp import gcp_link_workloads_to_nat
from modules.resource_transformers import point_along_references

JSON_DIR = Path(__file__).parent / "json"

NETWORK = "google_compute_network.main"
SUBNET, OTHER = "google_compute_subnetwork.apps", "google_compute_subnetwork.other"
ROUTER, NAT = "google_compute_router.egress", "google_compute_router_nat.egress"
VM = "google_compute_instance.web"
RUN, JOB = "google_cloud_run_v2_service.api", "google_cloud_run_v2_job.nightly"
TEMPLATE = "google_compute_instance_template.web"
GROUP = "google_compute_region_instance_group_manager.web"


def _linked(workload, plan, nat=None, subnet=None, box=SUBNET, more=None):
    """The graph after linking one workload drawn in a subnet, or outside it."""
    metadata = {
        NETWORK: {"name": "main"},
        SUBNET: {"name": "apps", "region": "europe-west2", **(subnet or {})},
        OTHER: {"name": "other", "region": "europe-west2"},
        ROUTER: {"name": "egress", "region": "europe-west2"},
        NAT: {"router": "${google_compute_router.egress.name}", **(nat or {})},
        workload: plan,
        **(more or {}),
    }
    graph = {
        NETWORK: [SUBNET, OTHER, ROUTER, NAT],
        SUBNET: [],
        OTHER: [],
        ROUTER: [NAT],
        NAT: [],
        workload: [],
        **{name: [] for name in more or {}},
    }
    if box:
        graph[box].append(workload)
    return gcp_link_workloads_to_nat(
        {
            "graphdict": graph,
            "meta_data": copy.deepcopy(metadata),
            "original_metadata": metadata,
            "provider_detection": {"primary_provider": "gcp"},
        }
    )


PRIVATE = {"network_interface": [{"subnetwork": "apps"}]}


def test_a_private_vm_goes_out_through_the_nat():
    tfdata = _linked(VM, PRIVATE)
    assert tfdata["graphdict"][VM] == [NAT]
    assert tfdata["meta_data"][VM]["edge_labels"] == [{NAT: GCP_NAT_LABEL}]


def test_a_vm_with_an_external_address_does_not():
    public = {"network_interface": [{"subnetwork": "apps", "access_config": [{}]}]}
    assert _linked(VM, public)["graphdict"][VM] == []


@pytest.mark.parametrize("region", ["us-central1", True])
def test_a_nat_serves_its_own_region_only(region):
    """True is a region Terraform knows only after apply: no guess is made."""
    assert _linked(VM, PRIVATE, subnet={"region": region})["graphdict"][VM] == []


@pytest.mark.parametrize("box, arrows", [(SUBNET, [NAT]), (OTHER, [])])
def test_a_nat_with_a_list_of_subnets_serves_those(box, arrows):
    nat = {
        "source_subnetwork_ip_ranges_to_nat": "LIST_OF_SUBNETWORKS",
        "subnetwork": [{"name": "projects/p/regions/europe-west2/subnetworks/apps"}],
    }
    assert _linked(VM, PRIVATE, nat=nat, box=box)["graphdict"][VM] == arrows


@pytest.mark.parametrize("egress, arrows", [("ALL_TRAFFIC", [NAT]), (None, [])])
def test_cloud_run_uses_the_nat_when_all_its_traffic_goes_through_the_network(
    egress, arrows
):
    access = {"egress": egress, "subnetwork": "${google_compute_subnetwork.apps.id}"}
    service = {"template": [{"vpc_access": [access]}]}
    job = {"template": [{"template": [{"vpc_access": [access]}]}]}
    assert _linked(RUN, service, box=None)["graphdict"][RUN] == arrows
    assert _linked(JOB, job, box=None)["graphdict"][JOB] == arrows


@pytest.mark.parametrize("access, arrows", [({}, [NAT]), ({"access_config": [{}]}, [])])
def test_an_instance_group_goes_by_its_template(access, arrows):
    interface = {"subnetwork": "${google_compute_subnetwork.apps.id}", **access}
    group = {"version": [{"instance_template": "${%s.id}" % TEMPLATE}]}
    template = {TEMPLATE: {"network_interface": [interface]}}
    linked = _linked(GROUP, group, box=None, more=template)
    assert linked["graphdict"][GROUP] == arrows


def test_the_arrow_is_not_turned_round():
    """Arrows to other services from a VM are; a VM is a forced destination."""
    graph = graphmaker.reverse_relations(_linked(VM, PRIVATE))["graphdict"]
    assert graph[VM] == [NAT]
    assert VM not in graph[NAT]


def test_from_a_plan_the_nat_is_in_its_network_and_serves_the_private_workloads():
    graph = json.loads((JSON_DIR / "expected-gcp-cloud-nat.json").read_text())
    assert NAT in graph[NETWORK]
    served = [n for n in graph if NAT in graph[n] and n not in (NETWORK, ROUTER)]
    assert served == [RUN, "google_compute_instance.private"]


STREAM, BUCKET = "aws_kinesis_firehose_delivery_stream.s", "aws_s3_bucket.b"
LOGS, ROLE = "aws_cloudwatch_log_group.l", "aws_iam_role.r"


def _stream_graph(graph, users):
    tfdata = {"graphdict": graph, "original_graphdict": users, "meta_data": {}}
    return point_along_references(
        tfdata,
        ["aws_kinesis_firehose_delivery_stream"],
        only_with=["aws_s3_bucket", "aws_cloudwatch_log_group"],
    )["graphdict"]


def test_a_stream_points_at_where_it_delivers_and_its_role_at_it():
    graph = _stream_graph(
        {BUCKET: [STREAM], LOGS: [STREAM], ROLE: [STREAM], STREAM: []},
        {BUCKET: [STREAM], LOGS: [STREAM], ROLE: [STREAM], STREAM: []},
    )
    assert graph == {BUCKET: [], LOGS: [], ROLE: [STREAM], STREAM: [BUCKET, LOGS]}


def test_from_a_plan_logs_feed_one_stream_and_take_the_errors_of_another():
    """Log groups are drawn as one icon, so only the streams differ."""
    graph = json.loads((JSON_DIR / "expected-firehose-sources.json").read_text())
    logs = "aws_cloudwatch_log_group.cloudwatch"
    shipper = "aws_kinesis_firehose_delivery_stream.shipper"
    clicks = "aws_kinesis_firehose_delivery_stream.clicks"
    assert graph[logs] == [shipper]
    assert graph[shipper] == ["aws_s3_bucket.lake"]
    assert graph[clicks] == [logs, "aws_s3_bucket.lake"]
    assert graph["aws_kinesis_stream.clicks"] == [clicks]


@pytest.mark.parametrize(
    "path, value",
    [
        ("a", [{"b": 1}]),
        ("a.b", 1),
        ("a.b.c", None),
        ("none.b", None),
        ("empty.b", None),
    ],
)
def test_an_attribute_is_read_through_nested_blocks(path, value):
    assert helpers.attribute_at({"a": [{"b": 1}], "empty": []}, path) == value
