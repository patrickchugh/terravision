"""NAT and Data Firehose arrows, and the way out to the internet."""

import copy
import json
from pathlib import Path

import pytest

from modules import annotations, graphmaker, helpers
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


INTERNET = "tv_gcp_internet.internet"


@pytest.mark.parametrize(
    "node, plan, arrows",
    [
        (NAT, {"type": "PUBLIC"}, [INTERNET]),
        (NAT, {"type": "PRIVATE"}, []),
        ("google_compute_address.a", {"address_type": "EXTERNAL"}, [INTERNET]),
        ("google_compute_address.a", {"address_type": "INTERNAL"}, []),
        # Only exchanges routes: no traffic passes through it
        (ROUTER, {}, []),
    ],
)
def test_what_faces_the_internet_on_google_points_at_it(node, plan, arrows):
    tfdata = {
        "graphdict": {node: []},
        "meta_data": {node: {}},
        "original_metadata": {node: plan},
        "provider_detection": {"primary_provider": "gcp"},
    }
    assert annotations.add_annotations(tfdata)["graphdict"][node] == arrows


AZURE_NAT, AZURE_INTERNET = "azurerm_nat_gateway.egress", "tv_azurerm_internet.internet"
EGRESS_IP, WEB_IP = "azurerm_public_ip.egress", "azurerm_public_ip.web"


@pytest.mark.parametrize(
    "provider, graph, two_way",
    [
        (
            "gcp",
            {NAT: [INTERNET], "google_compute_address.a": [INTERNET], INTERNET: []},
            {frozenset(("google_compute_address.a", INTERNET))},
        ),
        # So is the arrow from the address the NAT sends traffic out from
        (
            "azure",
            {
                AZURE_NAT: [EGRESS_IP],
                EGRESS_IP: [AZURE_INTERNET],
                WEB_IP: [AZURE_INTERNET],
                AZURE_INTERNET: [],
            },
            {frozenset((WEB_IP, AZURE_INTERNET))},
        ),
    ],
)
def test_a_nat_reaches_the_internet_one_way(provider, graph, two_way):
    tfdata = {"graphdict": graph, "provider_detection": {"primary_provider": provider}}
    assert helpers.find_bidirectional_links(tfdata)["bidirectional_edges"] == two_way


def test_users_do_not_come_in_through_the_address_of_a_nat():
    """Each Azure public IP is an icon of its own (issue #393)."""
    tfdata = {
        "graphdict": {
            AZURE_NAT: [EGRESS_IP],
            EGRESS_IP: [],
            WEB_IP: ["azurerm_lb.web"],
            "azurerm_lb.web": [],
        },
        "meta_data": {},
        "provider_detection": {"primary_provider": "azure"},
    }
    graph = annotations.add_entry_points(tfdata)["graphdict"]
    assert graph["tv_azurerm_users.users"] == [WEB_IP]


def test_a_public_ip_in_three_zones_is_one_address():
    graph = json.loads((JSON_DIR / "expected-azure-appgw-lb.json").read_text())
    addresses = [n for n in graph if n.startswith("azurerm_public_ip.")]
    assert addresses == ["azurerm_public_ip.appgw", "azurerm_public_ip.lb"]


def test_azure_workloads_go_out_through_the_nat_of_their_subnet():
    """A VM by its network interface, a scale set by its own subnet_id."""
    graph = json.loads((JSON_DIR / "expected-azure-nat-gateway.json").read_text())
    nat = "azurerm_nat_gateway.egress"
    served = [n for n in graph if nat in graph[n] and not helpers.is_group(n)]
    assert served == [
        "azurerm_linux_virtual_machine.vm",
        "azurerm_linux_virtual_machine_scale_set.web",
    ]
    assert graph[nat] == [EGRESS_IP]
    assert graph[EGRESS_IP] == [AZURE_INTERNET]
    assert "tv_azurerm_users.users" not in graph
    assert not any("association" in node for node in graph)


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
