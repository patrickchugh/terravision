"""Implied arrows from a VM, and load balancers with subnet_mapping blocks."""

from modules import graphmaker
from modules.resource_handlers_aws import aws_handle_lb


def test_a_vm_points_at_its_logs_and_a_sink_at_its_bucket():
    """A forced destination (a VM) keeps the arrow an auto annotation drew."""
    vm, sink = "google_compute_instance.vm", "google_logging_project_sink.logging"
    graph = {
        vm: [sink, "google_pubsub_topic.t"],
        sink: [],
        "google_pubsub_topic.t": [],
        "google_storage_bucket.logs": [sink],
    }
    tfdata = {
        "graphdict": graph,
        "provider_detection": {"primary_provider": "gcp"},
    }
    graph = graphmaker.reverse_relations(tfdata)["graphdict"]
    assert graph[vm] == [sink]
    assert graph["google_pubsub_topic.t"] == [vm]
    assert graph[sink] == ["google_storage_bucket.logs"]


def _nlb(attributes):
    nlb = {"load_balancer_type": "network", **attributes}
    return {
        "provider_detection": {"primary_provider": "aws"},
        "all_resource": {"main.tf": [{"aws_lb": {"n": nlb}}]},
        "graphdict": {
            "aws_lb.n": [],
            "aws_subnet.a": ["aws_lb.n"],
            "aws_subnet.b": ["aws_lb.n"],
        },
        "meta_data": {"aws_lb.n": dict(nlb), "aws_subnet.a": {}, "aws_subnet.b": {}},
    }


def test_a_load_balancer_is_in_each_subnet_of_its_subnet_mapping():
    """Issue #390: as with subnets = [...]; the Elastic IPs do not count."""
    mapping = [
        {
            "subnet_id": f"${{aws_subnet.{s}.id}}",
            "allocation_id": f"${{aws_eip.{s}.id}}",
        }
        for s in "ab"
    ]
    tfdata = _nlb({"subnet_mapping": mapping})
    graphmaker.detect_and_set_counts(tfdata)
    assert tfdata["meta_data"]["aws_lb.n"]["count"] == 2
    graph = aws_handle_lb(tfdata)["graphdict"]
    assert graph["aws_subnet.a"] == graph["aws_subnet.b"] == ["aws_nlb.elb"]
    assert graph["aws_lb.n"] == ["aws_nlb.elb"]
