"""Add an AgentCore CLI project's agent layer to a Terraform diagram (issue #315).

A common way to build on Amazon Bedrock AgentCore keeps networking, IAM,
Lambdas and storage in Terraform and deploys the runtimes, gateway and memory
with the AgentCore CLI, from ``agentcore/agentcore.json``. The Terraform plan
then holds only the roles and tools those parts use, so the diagram has no
agent at all. This module reads that file and adds its runtimes, memories,
gateways, gateway targets, credential providers and policy engines as nodes,
linked to the Terraform resources they use:

- a runtime to its execution role, and to whatever its environment variables
  name (a table, topic, queue, bucket or function, by name or ARN), its
  gateway (a gateway URL) and its memory (a memory ID);
- a runtime with a Cognito JWT authorizer to the plan's Cognito user pool,
  when there is exactly one;
- a gateway to each Lambda tool it calls, and to its other targets
  (connectors, OpenAPI), each target to the credential provider it uses;
- a gateway to its policy engine.

Links are written in Terraform's direction (what is used -> its user), so
the rest of the pipeline treats them like links from the plan: the runtime
and gateway are forced origins (AWS_FORCED_ORIGIN) and gateway targets that
call a Lambda fold into gateway -> function arrows
(aws_handle_agentcore_gateway_targets).

Only names and settings are read: environment variable values are matched
against the plan and never copied into the diagram, as they may hold
secrets.

The file is found in the source folder or a folder above it, up to the
repository root: ``agentcore/agentcore.json`` or ``agentcore.json``.
``TV_AGENTCORE`` set to a path uses that file; set to ``off`` it turns this
off.
"""

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import click

import modules.helpers as helpers

RUNTIME = "aws_bedrockagentcore_agent_runtime"
MEMORY = "aws_bedrockagentcore_memory"
GATEWAY = "aws_bedrockagentcore_gateway"
TARGET = "aws_bedrockagentcore_gateway_target"
# The Terraform types an AgentCore CLI credential becomes, by kind
IDENTITY_PROVIDER_TYPES = {
    "keys": "aws_bedrockagentcore_api_key_credential_provider",
    "oauth2": "aws_bedrockagentcore_oauth2_credential_provider",
}
POLICY_ENGINE = "aws_bedrockagentcore_policy_engine"
EVALUATOR = "aws_bedrockagentcore_evaluator"
ONLINE_EVAL = "aws_bedrockagentcore_online_evaluation_config"

# Plan attributes that name a resource, for matching environment variables
_NAME_KEYS = (
    "name",
    "function_name",
    "bucket",
    "table_name",
    "topic_name",
    "queue_name",
    "vector_bucket_name",
    "repository_name",
    "secret_name",
)


def find_project(codepath: Any) -> Optional[Path]:
    """The agentcore.json for this source, or None."""
    setting = os.environ.get("TV_AGENTCORE", "").strip()
    if setting.lower() in ("off", "false", "0", "no"):
        return None
    if setting:
        path = Path(setting).expanduser()
        return path if path.is_file() else None
    paths = codepath if isinstance(codepath, list) else [codepath]
    for start in paths:
        if not start or not os.path.isdir(str(start)):
            continue
        folder = Path(str(start)).resolve()
        for candidate_dir in [folder, *folder.parents]:
            for name in ("agentcore/agentcore.json", "agentcore.json"):
                candidate = candidate_dir / name
                if candidate.is_file():
                    return candidate
            # Stop at the repository root: a file above it belongs to
            # another project
            if (candidate_dir / ".git").exists():
                break
    return None


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", str(name).lower()).strip("_") or "unnamed"


def _kind(node: str) -> str:
    return helpers.get_no_module_name(node).split(".")[0]


def _plan_names(tfdata: Dict[str, Any]) -> Dict[str, List[str]]:
    """Each known name or ARN in the plan -> the nodes that carry it."""
    metadata = tfdata.get("original_metadata") or tfdata.get("meta_data") or {}
    hidden = set(tfdata.get("hidden") or [])
    index: Dict[str, List[str]] = {}
    for node in tfdata["graphdict"]:
        # A hidden resource (a bucket notification carrying its bucket's
        # name) is never what a setting means
        if _kind(node) in hidden:
            continue
        meta = metadata.get(node)
        if not isinstance(meta, dict):
            continue
        for key in _NAME_KEYS + ("arn",):
            value = meta.get(key)
            if isinstance(value, str) and value and value != "True":
                index.setdefault(value, []).append(node)
    return index


def _candidates(value: str) -> Iterable[str]:
    """The names a setting's value may refer to: itself, and an ARN's tail."""
    yield value
    if value.startswith("arn:"):
        tail = value.split(":", 5)[-1]
        yield tail
        yield tail.split("/")[-1]
        yield tail.split(":")[-1]


def _names(name: str, value: str) -> bool:
    """Whether ``value`` (an ID or URL) holds ``name`` as a whole part."""
    return bool(re.search(rf"(^|[^A-Za-z0-9]){re.escape(name)}([^A-Za-z0-9]|$)", value))


def _link(graph: Dict[str, List[str]], source: str, target: str) -> None:
    if source != target and target not in graph.setdefault(source, []):
        graph[source].append(target)


def _add_node(tfdata: Dict[str, Any], node: str, meta: Dict[str, Any]) -> bool:
    """Add ``node`` unless the plan already has it. True when added."""
    if node in tfdata["graphdict"]:
        return False
    meta = {**meta, "module": "main", "_agentcore_json": True}
    tfdata["graphdict"][node] = []
    tfdata.setdefault("meta_data", {})[node] = dict(meta)
    tfdata.setdefault("original_metadata", {})[node] = dict(meta)
    if isinstance(tfdata.get("node_list"), list):
        tfdata["node_list"].append(node)
    return True


def _existing(tfdata: Dict[str, Any], kind: str, name: str) -> Optional[str]:
    """A plan node of ``kind`` with the given name, when Terraform made it."""
    metadata = tfdata.get("original_metadata") or {}
    for node in tfdata["graphdict"]:
        if _kind(node) != kind:
            continue
        meta = metadata.get(node) or {}
        names = {
            meta.get(k)
            for k in ("name", "agent_runtime_name", "evaluator_name")
            if isinstance(meta.get(k), str)
        }
        if name in names:
            return node
    return None


def inject_agentcore_project(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Add the agent layer from agentcore.json, if the source has one."""
    path = find_project(tfdata.get("codepath"))
    if path is None:
        return tfdata
    try:
        project = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        click.echo(click.style(f"\n  WARNING: cannot read {path}: {err}", fg="yellow"))
        return tfdata
    if not isinstance(project, dict):
        return tfdata

    graph = tfdata["graphdict"]
    names = _plan_names(tfdata)
    added = []

    def node_for(kind: str, name: str, meta: Dict[str, Any]) -> str:
        found = _existing(tfdata, kind, name)
        if found:
            return found
        node = f"{kind}.{_slug(name)}"
        if _add_node(tfdata, node, {"name": name, **meta}):
            added.append(node)
        return node

    def plan_nodes(value: Any) -> List[str]:
        # Short or numeric settings ("1", "jwt") name nothing
        if not isinstance(value, str) or len(value) < 3 or value.isdigit():
            return []
        for candidate in _candidates(value):
            if candidate in names:
                return names[candidate]
        return []

    memories = {}
    for memory in project.get("memories") or []:
        name = memory.get("name")
        if name:
            memories[name] = node_for(
                MEMORY,
                name,
                {
                    "event_expiry_duration": memory.get("eventExpiryDuration"),
                    "strategies": [
                        s.get("type") for s in memory.get("strategies") or []
                    ],
                },
            )
            for role in plan_nodes(memory.get("executionRoleArn")):
                _link(graph, role, memories[name])

    credentials = {}
    for credential in project.get("credentials") or []:
        name = credential.get("name")
        if not name:
            continue
        kind = (
            IDENTITY_PROVIDER_TYPES["oauth2"]
            if "oauth" in str(credential.get("authorizerType")).lower()
            else IDENTITY_PROVIDER_TYPES["keys"]
        )
        credentials[name] = node_for(
            kind, name, {"type": credential.get("authorizerType")}
        )

    engines = {}
    for engine in project.get("policyEngines") or []:
        name = engine.get("name")
        if name:
            engines[name] = node_for(
                POLICY_ENGINE,
                name,
                {"policies": [p.get("name") for p in engine.get("policies") or []]},
            )

    gateways = {}
    for gateway in project.get("agentCoreGateways") or []:
        name = gateway.get("name")
        if not name:
            continue
        node = node_for(
            GATEWAY,
            name,
            {
                "protocol_type": gateway.get("protocolType"),
                "authorizer_type": gateway.get("authorizerType"),
            },
        )
        gateways[name] = node
        for role in plan_nodes(gateway.get("executionRoleArn")):
            _link(graph, role, node)
        engine = (gateway.get("policyEngineConfiguration") or {}).get(
            "policyEngineName"
        )
        if engine in engines:
            _link(graph, node, engines[engine])
        for target in gateway.get("targets") or []:
            tname = target.get("name")
            if not tname:
                continue
            lambda_arn = (target.get("lambdaFunctionArn") or {}).get("lambdaArn")
            tnode = node_for(
                TARGET,
                f"{name}_{tname}",
                {
                    "target_type": target.get("targetType"),
                    "lambda_arn": lambda_arn if isinstance(lambda_arn, str) else None,
                },
            )
            _link(graph, node, tnode)
            for function in plan_nodes(lambda_arn):
                _link(graph, function, tnode)
            credential = (target.get("outboundAuth") or {}).get("credentialName")
            if credential in credentials:
                _link(graph, tnode, credentials[credential])

    pools = [n for n in graph if _kind(n) == "aws_cognito_user_pool"]
    for runtime in project.get("runtimes") or []:
        name = runtime.get("name")
        if not name:
            continue
        node = node_for(
            RUNTIME,
            name,
            {
                "protocol": runtime.get("protocol"),
                "authorizer_type": runtime.get("authorizerType"),
                "environment_variables": [
                    e.get("name") for e in runtime.get("envVars") or [] if e.get("name")
                ],
                "endpoints": sorted((runtime.get("endpoints") or {}).keys()),
            },
        )
        for role in plan_nodes(runtime.get("executionRoleArn")):
            _link(graph, role, node)
        for variable in runtime.get("envVars") or []:
            value = variable.get("value")
            if not isinstance(value, str):
                continue
            for used in plan_nodes(value):
                _link(graph, used, node)
            if "gateway.bedrock-agentcore" in value:
                named = [g for n, g in gateways.items() if _names(n, value)]
                for gateway_node in named or (
                    list(gateways.values()) if len(gateways) == 1 else []
                ):
                    _link(graph, gateway_node, node)
            for mname, mnode in memories.items():
                if _names(mname, value):
                    _link(graph, mnode, node)
        discovery = str(
            (
                (runtime.get("authorizerConfiguration") or {}).get(
                    "customJwtAuthorizer"
                )
                or {}
            ).get("discoveryUrl", "")
        )
        if "cognito-idp" in discovery and len(pools) == 1:
            _link(graph, pools[0], node)

    for evaluator in project.get("evaluators") or []:
        name = evaluator.get("name")
        if name:
            node_for(EVALUATOR, name, {})
    for config in project.get("onlineEvalConfigs") or []:
        name = config.get("name")
        if name:
            node_for(ONLINE_EVAL, name, {})

    if added:
        click.echo(
            click.style(
                f"\nAdded {len(added)} AgentCore part(s) from {path}",
                fg="white",
                bold=True,
            )
        )
        for node in added:
            click.echo(f"   {node}")
    return tfdata
