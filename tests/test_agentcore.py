"""AgentCore diagrams (issue #315).

- Gateway targets that call a Lambda fold into gateway -> function arrows.
- The agent layer of an AgentCore CLI project (agentcore.json) is added to
  the Terraform diagram and linked to the plan's resources.
- The AgentCore parts share one box, except parts already in a network box.
"""

import json

import pytest

from modules import agentcore_project, resource_handlers_aws, resource_transformers

# Handler: gateway targets


def _tfdata(graph, metadata=None):
    return {
        "graphdict": graph,
        "meta_data": dict(metadata or {}),
        "original_metadata": dict(metadata or {}),
        "provider_detection": {"primary_provider": "aws"},
    }


def test_lambda_target_is_drawn_between_gateway_and_function():
    """The target stays in the full diagram (constitution IV)."""
    tfdata = _tfdata(
        {
            "aws_bedrockagentcore_gateway.tools": [
                "aws_bedrockagentcore_gateway_target.search"
            ],
            "aws_lambda_function.search": [
                "aws_bedrockagentcore_gateway_target.search"
            ],
            "aws_bedrockagentcore_gateway_target.search": [],
        }
    )
    graph = resource_handlers_aws.aws_handle_agentcore_gateway_targets(tfdata)[
        "graphdict"
    ]
    assert graph["aws_bedrockagentcore_gateway.tools"] == [
        "aws_bedrockagentcore_gateway_target.search"
    ]
    assert graph["aws_bedrockagentcore_gateway_target.search"] == [
        "aws_lambda_function.search"
    ]
    assert graph["aws_lambda_function.search"] == []


def test_literal_lambda_arn_is_matched_by_function_name():
    arn = "arn:aws:lambda:eu-west-1:123456789012:function:agent-tool-orders"
    tfdata = _tfdata(
        {
            "aws_bedrockagentcore_gateway.tools": [
                "aws_bedrockagentcore_gateway_target.orders"
            ],
            "aws_bedrockagentcore_gateway_target.orders": [],
            "aws_lambda_function.orders": [],
        },
        {
            "aws_bedrockagentcore_gateway_target.orders": {"lambda_arn": arn},
            "aws_lambda_function.orders": {"function_name": "agent-tool-orders"},
        },
    )
    graph = resource_handlers_aws.aws_handle_agentcore_gateway_targets(tfdata)[
        "graphdict"
    ]
    assert graph["aws_bedrockagentcore_gateway_target.orders"] == [
        "aws_lambda_function.orders"
    ]


def test_other_targets_stay_as_nodes_from_their_gateway():
    tfdata = _tfdata(
        {
            "aws_bedrockagentcore_gateway_target.web_search": [
                "aws_bedrockagentcore_gateway.tools"
            ],
            "aws_bedrockagentcore_gateway.tools": [],
        }
    )
    graph = resource_handlers_aws.aws_handle_agentcore_gateway_targets(tfdata)[
        "graphdict"
    ]
    assert graph["aws_bedrockagentcore_gateway.tools"] == [
        "aws_bedrockagentcore_gateway_target.web_search"
    ]
    assert graph["aws_bedrockagentcore_gateway_target.web_search"] == []


# The AgentCore box


def test_parts_already_in_a_network_box_stay_there():
    tfdata = _tfdata(
        {
            "aws_subnet.sandbox": ["aws_bedrockagentcore_code_interpreter.sandbox"],
            "aws_bedrockagentcore_code_interpreter.sandbox": [],
            "aws_bedrockagentcore_agent_runtime.agent": [],
            "aws_bedrockagentcore_memory.chat": [],
        }
    )
    graph = resource_transformers.group_shared_services(
        tfdata,
        ["aws_bedrockagentcore_"],
        group_name="aws_group.bedrock_agentcore",
        always_include="",
        skip_contained=True,
        minimum=2,
    )["graphdict"]
    assert graph["aws_group.bedrock_agentcore"] == [
        "aws_bedrockagentcore_agent_runtime.agent",
        "aws_bedrockagentcore_memory.chat",
    ]


def test_one_part_gets_no_box():
    tfdata = _tfdata({"aws_bedrockagentcore_memory.chat": []})
    graph = resource_transformers.group_shared_services(
        tfdata,
        ["aws_bedrockagentcore_"],
        group_name="aws_group.bedrock_agentcore",
        always_include="",
        skip_contained=True,
        minimum=2,
    )["graphdict"]
    assert "aws_group.bedrock_agentcore" not in graph


# agentcore.json

PROJECT = {
    "runtimes": [
        {
            "name": "agent",
            "executionRoleArn": "arn:aws:iam::123456789012:role/agent-runtime",
            "authorizerType": "CUSTOM_JWT",
            "authorizerConfiguration": {
                "customJwtAuthorizer": {
                    "discoveryUrl": "https://cognito-idp.eu-west-1.amazonaws.com/x/.well-known/openid-configuration"
                }
            },
            "envVars": [
                {"name": "MEMORY_ID", "value": "proj_default_chat-AbC123"},
                {
                    "name": "GATEWAY_URL",
                    "value": "https://proj-tools-x1.gateway.bedrock-agentcore.eu-west-1.amazonaws.com/mcp",
                },
                {"name": "TABLE", "value": "agent-sessions"},
                {"name": "TOPIC", "value": "arn:aws:sns:eu-west-1:123456789012:alerts"},
                {"name": "API_TOKEN", "value": "s3cr3t-value"},
                {"name": "FLAG", "value": "1"},
            ],
        }
    ],
    "memories": [{"name": "chat", "eventExpiryDuration": 30, "strategies": []}],
    "credentials": [
        {"name": "search-key", "authorizerType": "ApiKeyCredentialProvider"}
    ],
    "policyEngines": [{"name": "rules", "policies": [{"name": "allow_search"}]}],
    "agentCoreGateways": [
        {
            "name": "tools",
            "protocolType": "MCP",
            "executionRoleArn": "arn:aws:iam::123456789012:role/agent-gateway",
            "policyEngineConfiguration": {"policyEngineName": "rules"},
            "targets": [
                {
                    "name": "search",
                    "targetType": "lambdaFunctionArn",
                    "lambdaFunctionArn": {
                        "lambdaArn": "arn:aws:lambda:eu-west-1:123456789012:function:agent-search"
                    },
                },
                {
                    "name": "web",
                    "targetType": "openApiSchema",
                    "outboundAuth": {"type": "API_KEY", "credentialName": "search-key"},
                },
            ],
        }
    ],
}

PLAN = {
    "aws_iam_role.runtime": {"name": "agent-runtime"},
    "aws_iam_role.gateway": {"name": "agent-gateway"},
    "aws_lambda_function.search": {"function_name": "agent-search"},
    "aws_dynamodb_table.sessions": {"name": "agent-sessions"},
    "aws_sns_topic.alerts": {"name": "alerts"},
    "aws_cognito_user_pool.users": {"name": "users"},
}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.delenv("TV_AGENTCORE", raising=False)
    (tmp_path / ".git").mkdir()
    (tmp_path / "agentcore").mkdir()
    (tmp_path / "agentcore" / "agentcore.json").write_text(json.dumps(PROJECT))
    source = tmp_path / "infra" / "terraform"
    source.mkdir(parents=True)
    tfdata = _tfdata({node: [] for node in PLAN}, PLAN)
    tfdata["codepath"] = [str(source)]
    return tfdata


def test_project_is_found_above_the_source_up_to_the_repository(project, tmp_path):
    assert agentcore_project.find_project(project["codepath"]) == (
        tmp_path / "agentcore" / "agentcore.json"
    )
    # Not above the repository root
    other = tmp_path / "nested"
    (other / ".git").mkdir(parents=True)
    assert agentcore_project.find_project([str(other)]) is None


def test_project_can_be_turned_off_or_named(project, tmp_path, monkeypatch):
    monkeypatch.setenv("TV_AGENTCORE", "off")
    assert agentcore_project.find_project(project["codepath"]) is None
    named = tmp_path / "elsewhere.json"
    named.write_text("{}")
    monkeypatch.setenv("TV_AGENTCORE", str(named))
    assert agentcore_project.find_project(project["codepath"]) == named


def test_agent_layer_is_added_and_linked(project):
    graph = agentcore_project.inject_agentcore_project(project)["graphdict"]
    runtime = "aws_bedrockagentcore_agent_runtime.agent"
    gateway = "aws_bedrockagentcore_gateway.tools"
    # Links in Terraform's direction: what is used -> its user
    assert runtime in graph["aws_iam_role.runtime"]
    assert runtime in graph["aws_bedrockagentcore_memory.chat"]
    assert runtime in graph[gateway]
    assert runtime in graph["aws_dynamodb_table.sessions"]
    assert runtime in graph["aws_sns_topic.alerts"]
    assert runtime in graph["aws_cognito_user_pool.users"]
    assert gateway in graph["aws_iam_role.gateway"]
    assert "aws_bedrockagentcore_policy_engine.rules" in graph[gateway]
    # The Lambda target is linked from its function, for the handler to fold
    search = "aws_bedrockagentcore_gateway_target.tools_search"
    assert search in graph[gateway] and search in graph["aws_lambda_function.search"]
    web = "aws_bedrockagentcore_gateway_target.tools_web"
    assert graph[web] == ["aws_bedrockagentcore_api_key_credential_provider.search_key"]


def test_setting_values_are_never_copied(project):
    tfdata = agentcore_project.inject_agentcore_project(project)
    meta = tfdata["meta_data"]["aws_bedrockagentcore_agent_runtime.agent"]
    assert "API_TOKEN" in meta["environment_variables"]
    assert "s3cr3t-value" not in json.dumps(tfdata, default=str)


def test_parts_terraform_already_has_are_not_added_twice(project):
    project["graphdict"]["aws_bedrockagentcore_memory.main"] = []
    project["original_metadata"]["aws_bedrockagentcore_memory.main"] = {"name": "chat"}
    graph = agentcore_project.inject_agentcore_project(project)["graphdict"]
    assert "aws_bedrockagentcore_memory.chat" not in graph
    assert (
        "aws_bedrockagentcore_agent_runtime.agent"
        in graph["aws_bedrockagentcore_memory.main"]
    )
