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
- a gateway to its policy engine;
- built-in parts AWS runs: gateway connectors (web search, Bedrock
  knowledge bases) and the built-in browser and code interpreter a runtime
  connects to;
- outside services: MCP servers, passthrough endpoints and OpenAPI servers a
  gateway calls, drawn outside AWS by host name;
- the model a runtime or evaluator uses (Amazon Bedrock, or an outside
  provider's API);
- the KMS keys memories, policy engines and configuration bundles use;
- knowledge bases, harnesses, configuration bundles, MCP runtime tools and
  targets not yet on a gateway.

Gateways and runtimes that speak MCP or A2A say so in their label, whether
they come from agentcore.json or Terraform (enrich_agentcore).

Links are written in Terraform's direction (what is used -> its user), so
the rest of the pipeline treats them like links from the plan: the runtime
and gateway are forced origins (AWS_FORCED_ORIGIN) and gateway targets that
call a Lambda fold into gateway -> function arrows
(aws_handle_agentcore_gateway_targets).

Only names and settings are read: environment variable values are matched
against the plan and never copied into the diagram, as they may hold
secrets. The exceptions are AWS's own identifiers: a Bedrock model ID and
the built-in tool IDs (aws.browser.v1, aws.codeinterpreter.v1). Outside
endpoints are shown by host name only, never their path or query.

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
from urllib.parse import urlparse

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
BROWSER = "aws_bedrockagentcore_browser"
CODE_INTERPRETER = "aws_bedrockagentcore_code_interpreter"
HARNESS = "aws_bedrockagentcore_harness"
KNOWLEDGE_BASE = "aws_bedrockagent_knowledge_base"
LAMBDA = "aws_lambda_function"
KMS_KEY = "aws_kms_key"
# TerraVision's own nodes, for things no Terraform type describes: the
# Bedrock model, a configuration bundle (AgentCore CLI only), and a server
# outside AWS
BEDROCK_MODEL = "tv_aws_bedrock_model"
CONFIG_BUNDLE = "tv_aws_agentcore_config_bundle"
OUTSIDE = "tv_aws_server"

# Gateway connectors AWS runs, by connectorId
CONNECTORS = {
    "web-search": "Web Search",
    "bedrock-knowledge-bases": "Knowledge Bases",
}
# Built-in tools a runtime names by AWS's identifier
BUILTIN_IDS = {
    "aws.browser.v1": (BROWSER, "Browser"),
    "aws.codeinterpreter.v1": (CODE_INTERPRETER, "Code Interpreter"),
}
# Model providers outside AWS, as drawn
PROVIDERS = {
    "anthropic": "Anthropic API",
    "openai": "OpenAI API",
    "gemini": "Google Gemini API",
    "openresponses": "OpenAI-compatible API",
}
# A Bedrock model or inference profile ID: safe to show, unlike other values
_MODEL_ID = re.compile(
    r"^(?:(?:us|eu|apac|us-gov|global)\.)?"
    r"(?:anthropic|amazon|meta|mistral|cohere|ai21|deepseek|qwen|openai|writer)"
    r"\.[a-z0-9][a-z0-9.:-]{2,}$"
)
_AWS_HOSTS = (".amazonaws.com", ".on.aws", ".aws.dev", ".api.aws")
_PROTOCOL_LABELS = {"MCP": "MCP server", "A2A": "A2A", "AGUI": "AG-UI"}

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


def _label(tfdata: Dict[str, Any], node: str, text: str) -> None:
    """Give a node a label, unless a terravision.yml update already does."""
    updates = tfdata.setdefault("annotations", {}).setdefault("update", {})
    updates.setdefault(node, {}).setdefault("label", text)


def _host(url: Any) -> Optional[str]:
    """The host name of an http(s) URL outside AWS, and nothing else from it.

    AWS's own hosts (a Lambda function URL, an API Gateway stage) are not
    outside services, so they give None.
    """
    if not isinstance(url, str) or "://" not in url:
        return None
    host = urlparse(url).hostname
    if not host or "{" in host or host.endswith(_AWS_HOSTS):
        return None
    return host


def _schema_host(project_dir: Path, source: Any) -> Optional[str]:
    """The server host an OpenAPI schema file in the project names."""
    path = ((source or {}).get("inline") or {}).get("path")
    if not isinstance(path, str):
        return None
    candidate = (project_dir / path).resolve()
    try:
        candidate.relative_to(project_dir.resolve())
        text = candidate.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        schema = json.loads(text)
    except ValueError:
        import yaml

        try:
            schema = yaml.safe_load(text)
        except yaml.YAMLError:
            return None
    servers = schema.get("servers") if isinstance(schema, dict) else None
    if isinstance(servers, list) and servers and isinstance(servers[0], dict):
        return _host(servers[0].get("url"))
    return None


def _outside(tfdata: Dict[str, Any], label: str, meta: Dict[str, Any]) -> str:
    """A server outside AWS, one node per label."""
    node = f"{OUTSIDE}.{_slug(label)}"
    if _add_node(tfdata, node, meta):
        _label(tfdata, node, label)
    return node


def _model_node(
    tfdata: Dict[str, Any], provider: Any, model: Optional[str] = None
) -> Optional[str]:
    """The node for the model a runtime or evaluator calls."""
    if not isinstance(provider, str) or not provider:
        return None
    if provider.lower() == "bedrock":
        node = f"{BEDROCK_MODEL}.{_slug(model or 'bedrock')}"
        if _add_node(tfdata, node, {"provider": "Bedrock", "model": model}):
            _label(
                tfdata, node, f"Amazon Bedrock {model}" if model else "Amazon Bedrock"
            )
        return node
    label = PROVIDERS.get(provider.lower(), f"{provider} API")
    return _outside(tfdata, label, {"provider": provider, "model": model})


def _builtin(tfdata: Dict[str, Any], kind: str, name: str) -> str:
    """A built-in part AWS runs, labelled as such."""
    node = f"{kind}.builtin_{_slug(name)}"
    if _add_node(tfdata, node, {"name": name, "built_in": True}):
        # Short enough for a card: "Code Interpreter (built-in)" wraps once
        _label(tfdata, node, f"{name} (built-in)")
    return node


def _cognito_authorizer(part: Dict[str, Any]) -> bool:
    """Whether a runtime or gateway checks Cognito tokens (a JWT authorizer)."""
    jwt = (part.get("authorizerConfiguration") or {}).get("customJwtAuthorizer") or {}
    return "cognito-idp" in str(jwt.get("discoveryUrl", ""))


def inject_agentcore_project(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Add the agent layer from agentcore.json, if the source has one."""
    path = find_project(tfdata.get("codepath"))
    if path is None:
        return enrich_agentcore(tfdata)
    try:
        project = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        click.echo(click.style(f"\n  WARNING: cannot read {path}: {err}", fg="yellow"))
        return enrich_agentcore(tfdata)
    if not isinstance(project, dict):
        return enrich_agentcore(tfdata)
    # Schema paths in the file are relative to the project folder, the one
    # holding agentcore/
    project_dir = path.parent.parent if path.parent.name == "agentcore" else path.parent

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

    keys: Dict[str, str] = {}

    def key_for(arn: Any, owner: str) -> Optional[str]:
        """The KMS key an ARN names: the plan's, or a node for it."""
        if not isinstance(arn, str) or not arn.startswith("arn:"):
            return None
        found = [n for n in plan_nodes(arn) if _kind(n) == KMS_KEY]
        if found:
            return found[0]
        # A key from outside the plan: one node per key, however many use it
        if arn not in keys:
            keys[arn] = f"{KMS_KEY}.{_slug(owner)}_key"
            if _add_node(tfdata, keys[arn], {"name": f"{owner} key"}):
                added.append(keys[arn])
        return keys[arn]

    def use_key(node: str, arn: Any, owner: str) -> None:
        key = key_for(arn, owner)
        if key:
            _link(graph, node, key)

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
            use_key(memories[name], memory.get("encryptionKeyArn"), name)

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
            use_key(engines[name], engine.get("encryptionKeyArn"), name)

    runtime_names = {
        r.get("name") for r in project.get("runtimes") or [] if r.get("name")
    }
    # (node, runtime name) links made once the runtimes exist
    runtime_links: List[Any] = []

    def add_target(target: Dict[str, Any], prefix: str, gateway_node: Any) -> None:
        """A gateway target, and what it calls."""
        tname = target.get("name")
        if not tname:
            return
        kind = target.get("targetType")
        lambda_arn = (target.get("lambdaFunctionArn") or {}).get("lambdaArn")
        tnode = node_for(
            TARGET,
            f"{prefix}_{tname}",
            {
                "target_type": kind,
                "lambda_arn": lambda_arn if isinstance(lambda_arn, str) else None,
                "tools": [
                    t.get("name")
                    for t in target.get("toolDefinitions") or []
                    if isinstance(t, dict)
                ],
            },
        )
        if gateway_node:
            _link(graph, gateway_node, tnode)
        for function in plan_nodes(lambda_arn):
            _link(graph, function, tnode)
        if kind == "lambda":
            # The CLI builds and deploys this function itself
            function = f"{LAMBDA}.{_slug(prefix)}_{_slug(tname)}"
            if _add_node(
                tfdata, function, {"name": tname, "deployed_by": "AgentCore CLI"}
            ):
                added.append(function)
            _link(graph, function, tnode)
        elif kind == "connector":
            connector = target.get("connectorId")
            label = CONNECTORS.get(connector, str(connector or tname))
            # The target is the connector AWS runs: labelled as such, with
            # no node of its own
            _label(tfdata, tnode, f"{label} (built-in)")
        elif kind in ("mcpServer", "passthrough"):
            host = _host(target.get("endpoint"))
            if host:
                protocol = target.get("protocolType") or "MCP"
                what = "MCP server" if protocol == "MCP" else f"{protocol} endpoint"
                _link(graph, tnode, _outside(tfdata, f"{what} {host}", {"host": host}))
        elif kind in ("openApiSchema", "smithyModel"):
            host = _schema_host(project_dir, target.get("schemaSource"))
            if host:
                _link(graph, tnode, _outside(tfdata, f"API {host}", {"host": host}))
        elif kind == "httpRuntime" and target.get("runtime") in runtime_names:
            runtime_links.append((tnode, target["runtime"]))
        credential = (target.get("outboundAuth") or {}).get("credentialName")
        if credential in credentials:
            _link(graph, tnode, credentials[credential])

    pools = [n for n in graph if _kind(n) == "aws_cognito_user_pool"]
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
        if _cognito_authorizer(gateway) and len(pools) == 1:
            _link(graph, pools[0], node)
        engine = (gateway.get("policyEngineConfiguration") or {}).get(
            "policyEngineName"
        )
        if engine in engines:
            _link(graph, node, engines[engine])
        for target in gateway.get("targets") or []:
            add_target(target, name, node)

    for target in project.get("unassignedTargets") or []:
        add_target(target, "unassigned", None)

    runtimes: Dict[str, str] = {}
    for runtime in project.get("runtimes") or []:
        name = runtime.get("name")
        if not name:
            continue
        lifecycle = runtime.get("lifecycleConfiguration") or {}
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
                "model_provider": runtime.get("modelProvider"),
                "network_mode": runtime.get("networkMode"),
                "idle_session_timeout": lifecycle.get("idleRuntimeSessionTimeout"),
                "max_lifetime": lifecycle.get("maxLifetime"),
            },
        )
        runtimes[name] = node
        for role in plan_nodes(runtime.get("executionRoleArn")):
            _link(graph, role, node)
        model_id = None
        for variable in runtime.get("envVars") or []:
            value = variable.get("value")
            if not isinstance(value, str):
                continue
            # AWS's own identifiers are safe to show; nothing else is
            if value in BUILTIN_IDS:
                kind, label = BUILTIN_IDS[value]
                _link(graph, node, _builtin(tfdata, kind, label))
            if _MODEL_ID.match(value):
                model_id = value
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
        if _cognito_authorizer(runtime) and len(pools) == 1:
            _link(graph, pools[0], node)
        provider = runtime.get("modelProvider") or ("Bedrock" if model_id else None)
        model = _model_node(tfdata, provider, model_id)
        if model:
            # Written runtime -> model: a TerraVision node is not turned
            # round by reverse_relations
            _link(graph, node, model)
        # connections: what the runtime may call, by ARN or built in
        for connection in runtime.get("connections") or []:
            to = (connection or {}).get("to") or {}
            ctype, arn = to.get("type"), to.get("arn")
            used = plan_nodes(arn)
            if not used and isinstance(arn, str):
                tail = arn.rsplit("/", 1)[-1]
                pools_by_kind = {
                    "memory": memories,
                    "gateway": gateways,
                    "runtime": runtimes,
                }.get(ctype, {})
                used = [n for k, n in pools_by_kind.items() if _names(k, tail)]
            if not used and not arn and ctype in ("browser", "codeInterpreter"):
                kind = BROWSER if ctype == "browser" else CODE_INTERPRETER
                label = "Browser" if ctype == "browser" else "Code Interpreter"
                _link(graph, node, _builtin(tfdata, kind, label))
            for part in used:
                _link(graph, part, node)

    for tool in project.get("mcpRuntimeTools") or []:
        name = tool.get("name")
        if not name:
            continue
        tool_node = node_for(RUNTIME, name, {"protocol": "MCP", "mcp_tool": True})
        for binding in tool.get("bindings") or []:
            if binding.get("runtimeName") in runtime_names:
                runtime_links.append((tool_node, binding["runtimeName"]))
    for source, rname in runtime_links:
        if rname in runtimes:
            _link(graph, source, runtimes[rname])

    evaluators = {}
    for evaluator in project.get("evaluators") or []:
        name = evaluator.get("name")
        if not name:
            continue
        config = evaluator.get("config") or {}
        judge = config.get("llmAsAJudge") or {}
        evaluators[name] = node_for(EVALUATOR, name, {"level": evaluator.get("level")})
        if judge:
            model = judge.get("model")
            model = model if isinstance(model, str) and _MODEL_ID.match(model) else None
            used = _model_node(tfdata, judge.get("modelProvider") or "Bedrock", model)
            if used:
                _link(graph, evaluators[name], used)
        external = ((config.get("codeBased") or {}).get("external") or {}).get(
            "lambdaArn"
        )
        for function in plan_nodes(external):
            _link(graph, evaluators[name], function)
    for config in project.get("onlineEvalConfigs") or []:
        name = config.get("name")
        if not name:
            continue
        online = node_for(
            ONLINE_EVAL, name, {"sampling_rate": config.get("samplingRate")}
        )
        if config.get("agent") in runtimes:
            _link(graph, runtimes[config["agent"]], online)
        for evaluator in config.get("evaluators") or []:
            if evaluator in evaluators:
                _link(graph, evaluators[evaluator], online)

    for base in project.get("knowledgeBases") or []:
        name = base.get("name")
        if not name:
            continue
        sources = base.get("dataSources") or []
        kb = node_for(
            KNOWLEDGE_BASE,
            name,
            {"data_sources": [s.get("type") for s in sources if isinstance(s, dict)]},
        )
        for source in sources:
            uri = (source or {}).get("uri")
            if isinstance(uri, str) and uri.startswith("s3://"):
                for bucket in plan_nodes(uri[5:].split("/", 1)[0]):
                    _link(graph, bucket, kb)
        if base.get("gateway") in gateways:
            _link(graph, kb, gateways[base["gateway"]])
    for harness in project.get("harnesses") or []:
        if harness.get("name"):
            node_for(HARNESS, harness["name"], {})
    for bundle in project.get("configBundles") or []:
        name = bundle.get("name")
        if name:
            bundle_node = node_for(
                CONFIG_BUNDLE,
                name,
                {"components": sorted((bundle.get("components") or {}).keys())},
            )
            use_key(bundle_node, bundle.get("kmsKeyArn"), name)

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
    return enrich_agentcore(tfdata)


def enrich_agentcore(tfdata: Dict[str, Any]) -> Dict[str, Any]:
    """Mark MCP and A2A parts, and draw the MCP servers a gateway calls.

    Works on Terraform's AgentCore resources and on those read from
    agentcore.json alike: a gateway with protocol_type MCP, a runtime whose
    protocol is MCP or A2A, and a gateway target with an mcp_server
    endpoint, which becomes a server outside AWS named by its host.
    """
    graph = tfdata["graphdict"]
    metadata = tfdata.get("original_metadata") or tfdata.get("meta_data") or {}
    for node in list(graph):
        kind = _kind(node)
        meta = metadata.get(node) or {}
        if not isinstance(meta, dict):
            continue
        pretty = helpers.pretty_name(node).replace("\n", " ")
        if kind == GATEWAY and str(meta.get("protocol_type")).upper() == "MCP":
            _label(tfdata, node, f"{pretty} (MCP)")
        elif kind == RUNTIME:
            protocol = meta.get("protocol")
            if not isinstance(protocol, str):
                configs = meta.get("protocol_configuration") or [{}]
                first = configs[0] if isinstance(configs, list) and configs else {}
                protocol = (
                    first.get("server_protocol") if isinstance(first, dict) else None
                )
            text = _PROTOCOL_LABELS.get(str(protocol).upper())
            if text and meta.get("mcp_tool"):
                text = "MCP tool"
            if text:
                _label(tfdata, node, f"{pretty} ({text})")
        elif kind == TARGET:
            endpoint = _find_key(meta.get("target_configuration"), "endpoint")
            host = _host(endpoint)
            if host:
                _link(
                    graph, node, _outside(tfdata, f"MCP server {host}", {"host": host})
                )
    return tfdata


def _find_key(value: Any, key: str) -> Any:
    """The first value under ``key`` in nested Terraform blocks."""
    if isinstance(value, dict):
        if key in value:
            return value[key]
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            found = _find_key(item, key)
            if found is not None:
                return found
    return None
