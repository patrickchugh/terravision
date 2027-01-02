"""Users are drawn opening what nothing else in the diagram calls."""

import json
from pathlib import Path

import pytest

from modules import annotations

JSON = Path(__file__).parent / "json"
AZURE, GCP = "tv_azurerm_users.users", "tv_gcp_users_icon.users"
APP, RUN = "azurerm_container_app.web", "google_cloud_run_v2_service.web"


def _opened(provider, graph, metadata=None, notes=None):
    """What the users open once the entry points are added."""
    tfdata = {
        "graphdict": graph,
        "meta_data": {},
        "original_metadata": metadata or {},
        "annotations": notes or {},
        "provider_detection": {"primary_provider": provider},
    }
    graph = annotations.add_entry_points(tfdata)["graphdict"]
    return sorted(graph.get({"azure": AZURE, "gcp": GCP}[provider], []))


def _ingress(external):
    return {APP: {"ingress": [{"external_enabled": external}]}}


@pytest.mark.parametrize("external, opened", [(True, [APP]), (False, [])])
def test_users_open_a_container_app_only_with_external_ingress(external, opened):
    graph = {APP: ["azurerm_cognitive_account_project.p"]}
    graph["azurerm_cognitive_account_project.p"] = []
    graph["azurerm_container_app_environment.e"] = [APP]
    assert _opened("azure", graph, _ingress(external)) == opened


def test_what_stands_in_front_is_the_way_in():
    graph = {APP: [], "azurerm_cdn_frontdoor_origin.o": [APP]}
    assert _opened("azure", graph, _ingress(True)) == []


def test_a_box_around_an_app_does_not_call_it():
    graph = {APP: [], "azurerm_resource_group.g": [APP]}
    assert _opened("azure", graph, _ingress(True)) == [APP]


def test_users_call_an_agent_that_no_app_calls():
    project = "azurerm_cognitive_account_project.support"
    graph = {"tv_azurerm_foundry.f": [project], project: []}
    assert _opened("azure", graph) == [project]


@pytest.mark.parametrize(
    "ingress, opened",
    [
        ("INGRESS_TRAFFIC_ALL", [RUN]),
        (True, [RUN]),  # not known until it is applied, and open by default
        ("INGRESS_TRAFFIC_INTERNAL_ONLY", []),
    ],
)
def test_users_open_cloud_run_unless_it_is_internal(ingress, opened):
    engine = "google_vertex_ai_reasoning_engine.support"
    graph = {RUN: [engine], engine: []}
    assert _opened("gcp", graph, {RUN: {"ingress": ingress}}) == opened


def test_each_copy_reads_the_resource_it_came_from():
    graph = {f"{APP}~1": [], f"{APP}~2": []}
    assert _opened("azure", graph, _ingress(True)) == [f"{APP}~1", f"{APP}~2"]


def test_users_removed_in_terravision_yml_stay_out():
    assert _opened("gcp", {RUN: []}, notes={"remove": [GCP]}) == []


@pytest.mark.parametrize(
    "sample, users, opened",
    [
        ("azure-ai-foundry-agent", AZURE, {APP}),
        ("gcp-agent-engine", GCP, {RUN, "google_dialogflow_cx_agent.phone"}),
    ],
)
def test_the_agent_samples_show_who_opens_them(
    sample, users, opened, tmp_path, monkeypatch
):
    from click.testing import CliRunner

    from terravision.terravision import cli

    monkeypatch.chdir(tmp_path)
    source = str(JSON / f"{sample}-tfdata.json")
    arguments = ["graphdata", "--source", source, "--outfile", "g.json"]
    result = CliRunner().invoke(cli, arguments, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    graph = json.loads((tmp_path / "g.json").read_text())
    assert set(graph[users]) == opened
