"""Agent platforms on Azure and Google Cloud drawn as one system (issue #336)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from modules import azure_signin, helpers
from modules.config.cloud_config_azure import AZURE_NODE_VARIANTS
from modules.config.resource_handler_configs_gcp import GCP_PERMISSION_LINKS
from modules.resource_transformers import (
    draw_grants,
    group_shared_services,
    point_along_references,
)

TESTS_DIR = Path(__file__).parent
JSON_DIR = TESTS_DIR / "json"

AGENT = "google_vertex_ai_reasoning_engine.agent"
CALLER, TOOL = "google_cloud_run_v2_service.web", "google_cloud_run_v2_service.tool"
ACCOUNT, MODEL = "azurerm_cognitive_account.ai", "azurerm_cognitive_deployment.chat"


def _expected(name):
    return json.loads((JSON_DIR / f"expected-{name}.json").read_text())


# ------------------------------------------------- Arrows along references


def _pointed(graph, users, metadata=None, parents=None):
    tfdata = {
        "graphdict": graph,
        "original_graphdict": users,
        "meta_data": metadata or {},
    }
    patterns = ["google_vertex_ai_reasoning_engine", "azurerm_cognitive_deployment"]
    return point_along_references(tfdata, patterns, parents)["graphdict"]


def test_an_agent_is_called_by_one_service_and_calls_another():
    """Same type on both sides, so no list of types could settle it."""
    graph = _pointed(
        {AGENT: [CALLER, TOOL], CALLER: [AGENT], TOOL: [AGENT]},
        # Terraform's graph: from a resource to those that refer to it
        {AGENT: [CALLER], TOOL: [AGENT], CALLER: []},
    )
    assert graph == {AGENT: [TOOL], CALLER: [AGENT], TOOL: []}


@pytest.mark.parametrize("links", [{ACCOUNT: [MODEL]}, {MODEL: [ACCOUNT]}])
def test_a_part_is_pointed_at_by_its_whole(links):
    graph = _pointed(
        {ACCOUNT: [], MODEL: [], **links},
        {ACCOUNT: [MODEL], MODEL: []},
        {MODEL: {"cognitive_account_id": "${azurerm_cognitive_account.ai.id}"}},
        ["cognitive_account_id"],
    )
    assert graph == {ACCOUNT: [MODEL], MODEL: []}


def test_a_link_terraform_does_not_know_keeps_its_direction():
    graph = _pointed({AGENT: [TOOL], TOOL: []}, {})
    assert graph == {AGENT: [TOOL], TOOL: []}


def test_other_resources_are_left_alone():
    both_ways = {CALLER: [TOOL], TOOL: [CALLER]}
    assert _pointed(dict(both_ways), {TOOL: [CALLER]}) == both_ways


# ------------------------------------------------------------------ Grants


def _granted(member):
    grant = "google_cloud_run_v2_service_iam_member.invoke"
    account = "google_service_account.agent"
    tfdata = {
        "graphdict": {grant: [], account: [], TOOL: [grant]},
        "meta_data": {
            account: {},
            TOOL: {"name": "tool"},
            grant: {
                "member": member,
                "name": "${google_cloud_run_v2_service.tool.name}",
                "role": "roles/run.invoker",
            },
        },
    }
    return draw_grants(tfdata, GCP_PERMISSION_LINKS), grant, account


def test_a_google_grant_becomes_a_labelled_arrow():
    tfdata, grant, account = _granted(
        "serviceAccount:${google_service_account.agent.email}"
    )
    assert grant not in tfdata["graphdict"]
    assert tfdata["graphdict"][account] == [TOOL]
    assert "roles/run.invoker" in str(tfdata["meta_data"][account])


def test_a_grant_to_everyone_stays_visible():
    """A public service must not look private."""
    tfdata, grant, account = _granted("allUsers")
    assert tfdata["graphdict"] == {grant: [], account: [], TOOL: [grant]}


# ----------------------------------------------------------------- The box


@pytest.mark.parametrize("extra,boxed", [([], False), ([MODEL], True)])
def test_the_box_needs_more_than_ai_accounts(extra, boxed):
    """Two speech accounts are not an agent platform; one with a model is."""
    nodes = [ACCOUNT, "azurerm_cognitive_account.speech", *extra]
    tfdata = group_shared_services(
        {"graphdict": {n: [] for n in nodes}, "meta_data": {n: {} for n in nodes}},
        service_patterns=["azurerm_cognitive_"],
        group_name="azurerm_group.azure_ai_foundry",
        always_include="",
        minimum=2,
        only_with=["azurerm_cognitive_deployment"],
    )
    assert ("azurerm_group.azure_ai_foundry" in tfdata["graphdict"]) is boxed


def test_every_member_of_the_azure_box_is_in_the_resource_group():
    """Or the box is drawn outside it, half empty: a model names only its
    account, never the resource group."""
    graph = _expected("azure-ai-foundry-agent")
    box = graph["tv_azurerm_group.azure_ai_foundry"]
    assert len(box) == 5
    assert set(box) <= set(graph["azurerm_resource_group.agent"])


@pytest.mark.parametrize("name", ["azure-ai-foundry-agent", "gcp-agent-engine"])
def test_no_arrow_of_the_platform_points_both_ways(name):
    graph = _expected(name)
    box = next(k for k in graph if k.endswith(("azure_ai_foundry", "agent_platform")))
    for node in graph[box]:
        assert [n for n in graph[node] if node in graph.get(n, [])] == []


# ------------------------------------------------------------------- Icons


@pytest.mark.parametrize(
    "kind,drawn_as",
    [
        ("AIServices", "tv_azurerm_foundry"),
        ("OpenAI", "tv_azurerm_openai"),
        ("SpeechServices", "tv_azurerm_speech"),
        ("SomethingNew", False),
    ],
)
def test_an_ai_account_is_drawn_as_its_kind(kind, drawn_as):
    variant = helpers.check_variant(
        ACCOUNT,
        {"kind": kind},
        {"provider_detection": {"primary_provider": "azure"}},
    )
    assert variant == drawn_as
    assert "azurerm_cognitive_account" in AZURE_NODE_VARIANTS


# -------------------------------------------------- With today's providers


@pytest.mark.slow
@pytest.mark.parametrize(
    "fixture,name",
    [
        pytest.param(
            "azure_terraform/ai_foundry_agent",
            "azure-ai-foundry-agent",
            marks=pytest.mark.skipif(
                not azure_signin.is_supported(), reason="--mockcreds is Linux only"
            ),
        ),
        ("gcp_terraform/agent_engine", "gcp-agent-engine"),
    ],
)
def test_the_newest_provider_gives_the_same_diagram(fixture, name, tmp_path):
    """New resource types change most often; no cloud login is used."""
    code = tmp_path / "code"
    shutil.copytree(
        TESTS_DIR / "fixtures" / fixture,
        code,
        ignore=shutil.ignore_patterns(".terraform*"),
    )
    script = TESTS_DIR.parent / "terravision" / "terravision.py"
    command = [sys.executable, str(script), "graphdata"]
    options = ["--source", str(code), "--outfile", "graph.json", "--mockcreds"]
    result = subprocess.run(
        [*command, *options], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    assert json.loads((tmp_path / "graph.json").read_text()) == _expected(name)
