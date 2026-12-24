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


def _draw_targets(tfdata):
    """The handler, then the arrow directions AWS_FORCED_ORIGIN sets."""
    from modules import graphmaker

    tfdata = resource_handlers_aws.aws_handle_agentcore_gateway_targets(tfdata)
    return graphmaker.reverse_relations(tfdata)["graphdict"]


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
    graph = _draw_targets(tfdata)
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
    graph = _draw_targets(tfdata)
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
    graph = _draw_targets(tfdata)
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


# The wider agentcore.json: built-in tools, outside services, models, keys

WIDER = {
    "runtimes": [
        {
            "name": "agent",
            "modelProvider": "Bedrock",
            "protocol": "HTTP",
            "envVars": [
                {"name": "MODEL_ID", "value": "eu.anthropic.claude-sonnet-4-5-v1:0"},
                {"name": "TOOLS", "value": "aws.codeinterpreter.v1"},
            ],
            "connections": [{"id": "b", "to": {"type": "browser"}}],
            "lifecycleConfiguration": {"idleRuntimeSessionTimeout": 900},
        },
        {"name": "helper", "protocol": "A2A", "modelProvider": "Anthropic"},
    ],
    "memories": [
        {
            "name": "chat",
            "eventExpiryDuration": 30,
            "encryptionKeyArn": "arn:aws:kms:eu-west-1:123456789012:key/abc",
        }
    ],
    "policyEngines": [
        {
            "name": "rules",
            "encryptionKeyArn": "arn:aws:kms:eu-west-1:123456789012:key/abc",
        }
    ],
    "agentCoreGateways": [
        {
            "name": "tools",
            "protocolType": "MCP",
            "targets": [
                {
                    "name": "search",
                    "targetType": "connector",
                    "connectorId": "web-search",
                },
                {
                    "name": "docs",
                    "targetType": "mcpServer",
                    "endpoint": "https://mcp.example.com/v1/mcp?token=x",
                },
                {
                    "name": "fn",
                    "targetType": "lambda",
                    "toolDefinitions": [{"name": "lookup"}],
                },
                {
                    "name": "inside",
                    "targetType": "mcpServer",
                    "endpoint": "https://abc.lambda-url.eu-west-1.on.aws/",
                },
            ],
        }
    ],
    "unassignedTargets": [{"name": "later", "targetType": "connector"}],
    "knowledgeBases": [
        {
            "name": "handbook",
            "gateway": "tools",
            "dataSources": [{"type": "S3", "uri": "s3://agent-docs/handbook/"}],
        }
    ],
    "harnesses": [{"name": "smoke", "path": "harness/"}],
    "configBundles": [
        {
            "name": "prompts",
            "components": {"system": {}},
            "kmsKeyArn": "arn:aws:kms:eu-west-1:123456789012:key/abc",
        }
    ],
    "evaluators": [
        {
            "name": "judge",
            "level": "SESSION",
            "config": {"llmAsAJudge": {"model": "amazon.nova-pro-v1:0"}},
        }
    ],
    "onlineEvalConfigs": [
        {"name": "live", "agent": "agent", "evaluators": ["judge"], "samplingRate": 5}
    ],
}


@pytest.fixture
def wider(tmp_path, monkeypatch):
    monkeypatch.delenv("TV_AGENTCORE", raising=False)
    (tmp_path / ".git").mkdir()
    (tmp_path / "agentcore").mkdir()
    (tmp_path / "agentcore" / "agentcore.json").write_text(json.dumps(WIDER))
    plan = {
        "aws_s3_bucket.docs": {"bucket": "agent-docs"},
        "aws_kms_key.main": {"arn": "arn:aws:kms:eu-west-1:123456789012:key/abc"},
    }
    tfdata = _tfdata({node: [] for node in plan}, plan)
    tfdata["codepath"] = [str(tmp_path)]
    return agentcore_project.inject_agentcore_project(tfdata)


def _labels(tfdata):
    return {k: v["label"] for k, v in tfdata["annotations"]["update"].items()}


def test_built_in_tools_are_drawn_as_aws_services(wider):
    graph, labels = wider["graphdict"], _labels(wider)
    # The connector target is what AWS runs: labelled, with no extra node
    search = "aws_bedrockagentcore_gateway_target.tools_search"
    assert graph[search] == []
    assert labels[search] == "Web Search (built-in)"
    runtime = graph["aws_bedrockagentcore_agent_runtime.agent"]
    assert "aws_bedrockagentcore_browser.builtin_browser" in runtime
    assert "aws_bedrockagentcore_code_interpreter.builtin_code_interpreter" in runtime


def test_outside_mcp_servers_show_only_their_host(wider):
    graph, labels = wider["graphdict"], _labels(wider)
    server = "tv_aws_server.mcp_server_mcp_example_com"
    assert graph["aws_bedrockagentcore_gateway_target.tools_docs"] == [server]
    assert labels[server] == "MCP server mcp.example.com"
    assert "token=x" not in json.dumps(wider, default=str)
    # A Lambda function URL is in AWS, not an outside server
    assert graph["aws_bedrockagentcore_gateway_target.tools_inside"] == []


def test_mcp_and_a2a_parts_say_so(wider):
    # Labelled by the aws_bedrockagentcore_ handler, after the file is read
    labels = _labels(agentcore_project.enrich_agentcore(wider))
    assert labels["aws_bedrockagentcore_gateway.tools"].endswith("(MCP)")
    assert labels["aws_bedrockagentcore_agent_runtime.helper"].endswith("(A2A)")
    assert "aws_bedrockagentcore_agent_runtime.agent" not in labels


def test_models_are_drawn(wider):
    graph, labels = wider["graphdict"], _labels(wider)
    sonnet = "tv_aws_bedrock_model.eu_anthropic_claude_sonnet_4_5_v1_0"
    assert sonnet in graph["aws_bedrockagentcore_agent_runtime.agent"]
    assert labels[sonnet] == "Amazon Bedrock eu.anthropic.claude-sonnet-4-5-v1:0"
    assert (
        "tv_aws_server.anthropic_api"
        in graph["aws_bedrockagentcore_agent_runtime.helper"]
    )
    nova = "tv_aws_bedrock_model.amazon_nova_pro_v1_0"
    assert nova in graph["aws_bedrockagentcore_evaluator.judge"]


def test_keys_and_other_lists_are_linked(wider):
    graph = wider["graphdict"]
    for user in (
        "aws_bedrockagentcore_memory.chat",
        "aws_bedrockagentcore_policy_engine.rules",
        "tv_aws_agentcore_config_bundle.prompts",
    ):
        assert graph[user] == ["aws_kms_key.main"]
    handbook = "aws_bedrockagent_knowledge_base.handbook"
    assert handbook in graph["aws_s3_bucket.docs"]
    assert "aws_bedrockagentcore_gateway.tools" in graph[handbook]
    assert "aws_bedrockagentcore_harness.smoke" in graph
    assert "aws_bedrockagentcore_gateway_target.unassigned_later" in graph
    # The CLI deploys a lambda target's function itself
    assert graph["aws_lambda_function.tools_fn"] == [
        "aws_bedrockagentcore_gateway_target.tools_fn"
    ]
    live = "aws_bedrockagentcore_online_evaluation_config.live"
    assert live in graph["aws_bedrockagentcore_agent_runtime.agent"]
    assert live in graph["aws_bedrockagentcore_evaluator.judge"]


def test_runtime_settings_reach_the_details(wider):
    meta = wider["meta_data"]["aws_bedrockagentcore_agent_runtime.agent"]
    assert meta["model_provider"] == "Bedrock"
    assert meta["idle_session_timeout"] == 900
    tools = wider["meta_data"]["aws_bedrockagentcore_gateway_target.tools_fn"]
    assert tools["tools"] == ["lookup"]


def test_terraform_mcp_parts_are_marked():
    tfdata = _tfdata(
        {
            "aws_bedrockagentcore_gateway.g": [],
            "aws_bedrockagentcore_agent_runtime.r": [],
            "aws_bedrockagentcore_gateway_target.t": [],
        },
        {
            "aws_bedrockagentcore_gateway.g": {"protocol_type": "MCP"},
            "aws_bedrockagentcore_agent_runtime.r": {
                "protocol_configuration": [{"server_protocol": "MCP"}]
            },
            "aws_bedrockagentcore_gateway_target.t": {
                "target_configuration": [
                    {
                        "mcp": [
                            {
                                "mcp_server": [
                                    {"endpoint": "https://tools.example.org/mcp"}
                                ]
                            }
                        ]
                    }
                ]
            },
        },
    )
    tfdata = agentcore_project.enrich_agentcore(tfdata)
    labels = _labels(tfdata)
    assert labels["aws_bedrockagentcore_gateway.g"].endswith("(MCP)")
    assert labels["aws_bedrockagentcore_agent_runtime.r"].endswith("(MCP server)")
    assert tfdata["graphdict"]["aws_bedrockagentcore_gateway_target.t"] == [
        "tv_aws_server.mcp_server_tools_example_org"
    ]


# AgentCore Identity: implied for every runtime and gateway, by config


def _identity_pipeline(graph, metadata=None):
    from modules import annotations, graphmaker
    from modules.config.resource_handler_configs_aws import RESOURCE_HANDLER_CONFIGS

    tfdata = _tfdata(graph, metadata)
    tfdata["annotations"] = {}
    tfdata = annotations.add_annotations(tfdata)
    steps = RESOURCE_HANDLER_CONFIGS["aws_bedrockagentcore_"]
    tfdata = resource_transformers.apply_transformation_pipeline(
        tfdata, steps["transformations"]
    )
    return graphmaker.reverse_relations(tfdata)["graphdict"]


def test_every_runtime_and_gateway_gets_agentcore_identity():
    runtime = "aws_bedrockagentcore_agent_runtime.agent"
    gateway = "aws_bedrockagentcore_gateway.tools"
    graph = _identity_pipeline({runtime: [gateway], gateway: []})
    identity = "aws_bedrockagentcore_workload_identity.this"
    assert sorted(graph[identity]) == sorted([gateway, runtime])
    # The runtime still calls the gateway, not the other way round
    assert graph[runtime] == [gateway] and runtime not in graph[gateway]


def test_a_declared_workload_identity_is_used():
    runtime = "aws_bedrockagentcore_agent_runtime.agent"
    declared = "aws_bedrockagentcore_workload_identity.agent"
    graph = _identity_pipeline({runtime: [], declared: []})
    assert graph[declared] == [runtime]
    assert "aws_bedrockagentcore_workload_identity.this" not in graph


def test_a_jwt_authorizer_links_agentcore_identity_to_the_user_pool():
    runtime = "aws_bedrockagentcore_agent_runtime.agent"
    batch = "aws_bedrockagentcore_agent_runtime.batch"
    pool = "aws_cognito_user_pool.users"
    # The authorizer's discovery URL makes the pool point at the runtime;
    # the IAM-authorised batch runtime has no link to the pool
    graph = _identity_pipeline({pool: [runtime], runtime: [], batch: []})
    identity = "aws_bedrockagentcore_workload_identity.this"
    assert pool in graph[identity]
    assert runtime not in graph[pool] and pool not in graph[runtime]
    assert sorted(n for n in graph[identity] if n != pool) == sorted([batch, runtime])
