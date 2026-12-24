"""People and places outside AWS that the infrastructure implies.

Drawn by AWS_AUTO_ANNOTATIONS (config, not handler code), so a diagram
shows where requests come from without a terravision.yml.
"""

from modules import annotations, graphmaker


def _run(graph):
    tfdata = {
        "graphdict": graph,
        "meta_data": {},
        "annotations": {},
        "provider_detection": {"primary_provider": "aws"},
    }
    tfdata = annotations.add_annotations(tfdata)
    return graphmaker.reverse_relations(tfdata)["graphdict"]


def test_a_user_pool_implies_users_signing_in():
    graph = _run({"aws_cognito_user_pool.main": []})
    assert graph["tv_aws_users.users"] == ["aws_cognito_user_pool.main"]


def test_users_call_a_function_url_directly():
    graph = _run({"aws_lambda_function_url.web": []})
    assert graph["tv_aws_users.users"] == ["aws_lambda_function_url.web"]
    # The Internet icon stands for the internet gateway connection only
    assert "tv_aws_internet.internet" not in graph


def test_roles_anywhere_implies_a_workstation_outside_aws():
    graph = _run({"aws_rolesanywhere_trust_anchor.laptop": []})
    assert graph["tv_aws_client.workstation"] == [
        "aws_rolesanywhere_trust_anchor.laptop"
    ]


def test_the_token_vault_key_links_to_identity_and_the_kms_key():
    cmk = "aws_bedrockagentcore_token_vault_cmk.default"
    graph = _run(
        {
            cmk: [],
            "aws_kms_key.main": [],
            "aws_bedrockagentcore_agent_runtime.agent": [],
        }
    )
    assert cmk in graph["aws_bedrockagentcore_workload_identity.this"]
    assert graph[cmk] == ["aws_kms_key.main"]
