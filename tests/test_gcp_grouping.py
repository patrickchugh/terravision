"""Google Cloud boxes: load balancers, shared services, repeated types (#346)."""

from modules.graphmaker import group_repeated_types, handle_special_resources

BOX = "tv_gcp_load_balancer.http_load_balancer"
SHARED = "tv_gcp_logical_group.shared_services"


def _tfdata(graph):
    return {
        "node_list": list(graph),
        "graphdict": {k: list(v) for k, v in graph.items()},
        "meta_data": {k: {} for k in graph},
        "original_metadata": {},
        "provider_detection": {"primary_provider": "gcp"},
    }


def _balancer(name, health_check):
    c = "google_compute_"
    return {
        f"{c}global_forwarding_rule.{name}": [f"{c}target_http_proxy.{name}"],
        f"{c}target_http_proxy.{name}": [f"{c}url_map.{name}"],
        f"{c}url_map.{name}": [f"{c}backend_service.{name}"],
        f"{c}backend_service.{name}": [health_check],
    }


def test_each_load_balancer_has_its_own_box_even_with_a_shared_health_check():
    check = "google_compute_health_check.hc"
    graph = {**_balancer("a", check), **_balancer("b", check), check: []}
    graph = handle_special_resources(_tfdata(graph))["graphdict"]
    assert sorted(graph[BOX]) == sorted([*_balancer("a", check), check])
    assert sorted(graph[f"{BOX}~2"]) == sorted(_balancer("b", check))


def test_two_forwarding_rules_of_one_load_balancer_share_its_box():
    check = "google_compute_health_check.hc"
    graph = {**_balancer("a", check), check: []}
    graph["google_compute_global_forwarding_rule.https"] = [
        "google_compute_target_https_proxy.a"
    ]
    graph["google_compute_target_https_proxy.a"] = ["google_compute_url_map.a"]
    drawn = handle_special_resources(_tfdata(graph))["graphdict"]
    assert sorted(drawn[BOX]) == sorted(graph)
    assert f"{BOX}~2" not in drawn


def test_parts_the_plan_does_not_link_stay_in_the_only_load_balancer():
    graph = {
        "google_compute_global_forwarding_rule.a": ["google_compute_url_map.a"],
        "google_compute_url_map.a": [],
        "google_compute_backend_service.a": [],
    }
    drawn = handle_special_resources(_tfdata(graph))["graphdict"]
    assert sorted(drawn[BOX]) == sorted(graph)


def test_shared_services_are_boxed_when_there_are_two():
    services = ["google_kms_key_ring.kms", "google_secret_manager_secret.s"]
    graph = handle_special_resources(_tfdata({s: [] for s in services}))["graphdict"]
    assert sorted(graph[SHARED]) == services
    alone = handle_special_resources(_tfdata({services[0]: []}))["graphdict"]
    assert SHARED not in alone


def test_ten_of_a_type_get_a_box_on_every_cloud():
    for provider, kind, box in (
        ("gcp", "google_pubsub_topic", "tv_gcp_logical_group.google_pubsub_topic"),
        ("azure", "azurerm_servicebus_queue", "azurerm_group.azurerm_servicebus_queue"),
    ):
        nodes = [f"{kind}.q{i}" for i in range(10)]
        tfdata = _tfdata({n: [] for n in nodes})
        tfdata["provider_detection"]["primary_provider"] = provider
        assert sorted(group_repeated_types(tfdata)["graphdict"][box]) == nodes
