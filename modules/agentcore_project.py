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
they come from agentcore.json or Terraform (enrich_agentcore, run as the
aws_bedrockagentcore_ handler).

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


def _project_above(folder: Path) -> Optional[Path]:
    """The nearest agentcore.json, from a folder up to its repository root."""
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
        found = _project_above(Path(str(start)).resolve())
        if found:
            return found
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


def _named(entries: Any) -> List[Dict[str, Any]]:
    """The entries of a section that have a name; the rest cannot be drawn."""
    return [e for e in entries or [] if isinstance(e, dict) and e.get("name")]


class _ProjectReader:
    """Adds the parts one agentcore.json declares to the graph.

    One method per section of the file. ``read`` runs them in an order where
    each section's references are already drawn; links to runtimes, which
    come after the gateways that call them, wait in ``runtime_links``.
    """

    def __init__(
        self, tfdata: Dict[str, Any], project: Dict[str, Any], folder: Path
    ) -> None:
        self.tfdata = tfdata
        self.graph = tfdata["graphdict"]
        self.project = project
        self.folder = folder
        self.names = _plan_names(tfdata)
        self.added: List[str] = []
        self.keys: Dict[str, str] = {}
        self.memories: Dict[str, str] = {}
        self.credentials: Dict[str, str] = {}
        self.engines: Dict[str, str] = {}
        self.gateways: Dict[str, str] = {}
        self.runtimes: Dict[str, str] = {}
        self.evaluators: Dict[str, str] = {}
        self.runtime_names = {r["name"] for r in _named(project.get("runtimes"))}
        self.runtime_links: List[Any] = []
        self.pools = [n for n in self.graph if _kind(n) == "aws_cognito_user_pool"]

    def read(self) -> List[str]:
        """Add every section, and return the nodes that were new."""
        self.add_memories()
        self.add_credentials()
        self.add_policy_engines()
        self.add_gateways()
        self.add_runtimes()
        self.add_mcp_tools()
        self.link_runtimes()
        self.add_evaluations()
        self.add_knowledge_bases()
        self.add_harnesses_and_bundles()
        return self.added

    # -- shared steps

    def node_for(self, kind: str, name: str, meta: Dict[str, Any]) -> str:
        """The plan's node for this part, or a new one."""
        found = _existing(self.tfdata, kind, name)
        if found:
            return found
        node = f"{kind}.{_slug(name)}"
        if _add_node(self.tfdata, node, {"name": name, **meta}):
            self.added.append(node)
        return node

    def plan_nodes(self, value: Any) -> List[str]:
        """The plan's nodes an ARN, URL or name in the file refers to."""
        # Short or numeric settings ("1", "jwt") name nothing
        if not isinstance(value, str) or len(value) < 3 or value.isdigit():
            return []
        for candidate in _candidates(value):
            if candidate in self.names:
                return self.names[candidate]
        return []

    def link_used(self, value: Any, node: str) -> None:
        """Link what ``value`` refers to in the plan to the part using it."""
        for used in self.plan_nodes(value):
            _link(self.graph, used, node)

    def use_key(self, node: str, arn: Any, owner: str) -> None:
        """Link a part to the KMS key an ARN names: the plan's, or a new node."""
        if not isinstance(arn, str) or not arn.startswith("arn:"):
            return
        found = [n for n in self.plan_nodes(arn) if _kind(n) == KMS_KEY]
        # A key from outside the plan: one node per key, however many use it
        if not found and arn not in self.keys:
            self.keys[arn] = f"{KMS_KEY}.{_slug(owner)}_key"
            if _add_node(self.tfdata, self.keys[arn], {"name": f"{owner} key"}):
                self.added.append(self.keys[arn])
        _link(self.graph, node, found[0] if found else self.keys[arn])

    def link_user_pool(self, part: Dict[str, Any], node: str) -> None:
        """Link the one Cognito pool to a part whose tokens it issues."""
        if _cognito_authorizer(part) and len(self.pools) == 1:
            _link(self.graph, self.pools[0], node)

    # -- sections

    def add_memories(self) -> None:
        for memory in _named(self.project.get("memories")):
            name = memory["name"]
            strategies = [s.get("type") for s in memory.get("strategies") or []]
            node = self.memories[name] = self.node_for(
                MEMORY,
                name,
                {
                    "event_expiry_duration": memory.get("eventExpiryDuration"),
                    "strategies": strategies,
                },
            )
            self.link_used(memory.get("executionRoleArn"), node)
            self.use_key(node, memory.get("encryptionKeyArn"), name)

    def add_credentials(self) -> None:
        for credential in _named(self.project.get("credentials")):
            authorizer = credential.get("authorizerType")
            kind = "oauth2" if "oauth" in str(authorizer).lower() else "keys"
            self.credentials[credential["name"]] = self.node_for(
                IDENTITY_PROVIDER_TYPES[kind], credential["name"], {"type": authorizer}
            )

    def add_policy_engines(self) -> None:
        for engine in _named(self.project.get("policyEngines")):
            name = engine["name"]
            policies = [p.get("name") for p in engine.get("policies") or []]
            self.engines[name] = self.node_for(
                POLICY_ENGINE, name, {"policies": policies}
            )
            self.use_key(self.engines[name], engine.get("encryptionKeyArn"), name)

    def add_gateways(self) -> None:
        for gateway in _named(self.project.get("agentCoreGateways")):
            name = gateway["name"]
            node = self.gateways[name] = self.node_for(
                GATEWAY,
                name,
                {
                    "protocol_type": gateway.get("protocolType"),
                    "authorizer_type": gateway.get("authorizerType"),
                },
            )
            self.link_used(gateway.get("executionRoleArn"), node)
            self.link_user_pool(gateway, node)
            policy = gateway.get("policyEngineConfiguration") or {}
            if policy.get("policyEngineName") in self.engines:
                _link(self.graph, node, self.engines[policy["policyEngineName"]])
            for target in _named(gateway.get("targets")):
                self.add_target(target, name, node)
        for target in _named(self.project.get("unassignedTargets")):
            self.add_target(target, "unassigned", None)

    def add_target(
        self, target: Dict[str, Any], prefix: str, gateway: Optional[str]
    ) -> None:
        """A gateway target, and what it calls."""
        lambda_arn = (target.get("lambdaFunctionArn") or {}).get("lambdaArn")
        tools = [
            t.get("name")
            for t in target.get("toolDefinitions") or []
            if isinstance(t, dict)
        ]
        node = self.node_for(
            TARGET,
            f"{prefix}_{target['name']}",
            {
                "target_type": target.get("targetType"),
                "lambda_arn": lambda_arn if isinstance(lambda_arn, str) else None,
                "tools": tools,
            },
        )
        if gateway:
            _link(self.graph, gateway, node)
        self.link_used(lambda_arn, node)
        self.link_target_backend(target, prefix, node)
        credential = (target.get("outboundAuth") or {}).get("credentialName")
        if credential in self.credentials:
            _link(self.graph, node, self.credentials[credential])

    def link_target_backend(
        self, target: Dict[str, Any], prefix: str, node: str
    ) -> None:
        """Draw what a target of this type stands in front of."""
        kind, name = target.get("targetType"), target["name"]
        if kind == "lambda":
            # The CLI builds and deploys this function itself
            function = f"{LAMBDA}.{_slug(prefix)}_{_slug(name)}"
            meta = {"name": name, "deployed_by": "AgentCore CLI"}
            if _add_node(self.tfdata, function, meta):
                self.added.append(function)
            _link(self.graph, function, node)
        elif kind == "connector":
            connector = target.get("connectorId")
            label = CONNECTORS.get(connector, str(connector or name))
            # The target is the connector AWS runs: labelled as such, with
            # no node of its own
            _label(self.tfdata, node, f"{label} (built-in)")
        elif kind in ("mcpServer", "passthrough"):
            protocol = target.get("protocolType") or "MCP"
            what = "MCP server" if protocol == "MCP" else f"{protocol} endpoint"
            self.link_outside(node, what, _host(target.get("endpoint")))
        elif kind in ("openApiSchema", "smithyModel"):
            host = _schema_host(self.folder, target.get("schemaSource"))
            self.link_outside(node, "API", host)
        elif kind == "httpRuntime" and target.get("runtime") in self.runtime_names:
            self.runtime_links.append((node, target["runtime"]))

    def link_outside(self, node: str, what: str, host: Optional[str]) -> None:
        """Link a target to a server outside AWS, named by its host."""
        if host:
            server = _outside(self.tfdata, f"{what} {host}", {"host": host})
            _link(self.graph, node, server)

    def add_runtimes(self) -> None:
        for runtime in _named(self.project.get("runtimes")):
            self.add_runtime(runtime)

    def add_runtime(self, runtime: Dict[str, Any]) -> None:
        """A runtime, and everything its settings point it at."""
        name = runtime["name"]
        lifecycle = runtime.get("lifecycleConfiguration") or {}
        variables = runtime.get("envVars") or []
        node = self.runtimes[name] = self.node_for(
            RUNTIME,
            name,
            {
                "protocol": runtime.get("protocol"),
                "authorizer_type": runtime.get("authorizerType"),
                "environment_variables": [v["name"] for v in _named(variables)],
                "endpoints": sorted((runtime.get("endpoints") or {}).keys()),
                "model_provider": runtime.get("modelProvider"),
                "network_mode": runtime.get("networkMode"),
                "idle_session_timeout": lifecycle.get("idleRuntimeSessionTimeout"),
                "max_lifetime": lifecycle.get("maxLifetime"),
            },
        )
        self.link_used(runtime.get("executionRoleArn"), node)
        values = [v.get("value") for v in variables]
        values = [v for v in values if isinstance(v, str)]
        for value in values:
            self.link_variable(value, node)
        self.link_user_pool(runtime, node)
        self.link_model(runtime.get("modelProvider"), values, node)
        for connection in runtime.get("connections") or []:
            self.link_connection((connection or {}).get("to") or {}, node)

    def link_model(self, provider: Any, values: List[str], node: str) -> None:
        """Link a runtime to the model its settings or variables name."""
        models = [v for v in values if _MODEL_ID.match(v)]
        provider = provider or ("Bedrock" if models else None)
        model = _model_node(self.tfdata, provider, models[-1] if models else None)
        if model:
            # Written runtime -> model: a TerraVision node is not turned
            # round by reverse_relations
            _link(self.graph, node, model)

    def link_variable(self, value: str, node: str) -> None:
        """Link what an environment variable points the runtime at."""
        # AWS's own identifiers are safe to show; nothing else is
        if value in BUILTIN_IDS:
            kind, label = BUILTIN_IDS[value]
            _link(self.graph, node, _builtin(self.tfdata, kind, label))
        self.link_used(value, node)
        if "gateway.bedrock-agentcore" in value:
            named = [g for n, g in self.gateways.items() if _names(n, value)]
            if not named and len(self.gateways) == 1:
                named = list(self.gateways.values())
            for gateway in named:
                _link(self.graph, gateway, node)
        for name, memory in self.memories.items():
            if _names(name, value):
                _link(self.graph, memory, node)

    def link_connection(self, to: Dict[str, Any], node: str) -> None:
        """Link what the runtime may call, by ARN or built in."""
        kind, arn = to.get("type"), to.get("arn")
        used = self.plan_nodes(arn)
        if not used and isinstance(arn, str):
            tail = arn.rsplit("/", 1)[-1]
            declared = {
                "memory": self.memories,
                "gateway": self.gateways,
                "runtime": self.runtimes,
            }.get(kind, {})
            used = [n for name, n in declared.items() if _names(name, tail)]
        builtin = {
            "browser": (BROWSER, "Browser"),
            "codeInterpreter": (CODE_INTERPRETER, "Code Interpreter"),
        }.get(kind)
        if builtin and not used and not arn:
            _link(self.graph, node, _builtin(self.tfdata, *builtin))
        for part in used:
            _link(self.graph, part, node)

    def add_mcp_tools(self) -> None:
        for tool in _named(self.project.get("mcpRuntimeTools")):
            node = self.node_for(
                RUNTIME, tool["name"], {"protocol": "MCP", "mcp_tool": True}
            )
            for binding in tool.get("bindings") or []:
                if binding.get("runtimeName") in self.runtime_names:
                    self.runtime_links.append((node, binding["runtimeName"]))

    def link_runtimes(self) -> None:
        for source, name in self.runtime_links:
            if name in self.runtimes:
                _link(self.graph, source, self.runtimes[name])

    def add_evaluations(self) -> None:
        for evaluator in _named(self.project.get("evaluators")):
            self.add_evaluator(evaluator)
        for config in _named(self.project.get("onlineEvalConfigs")):
            self.add_online_evaluation(config)

    def add_evaluator(self, evaluator: Dict[str, Any]) -> None:
        """An evaluator, and the model or function that judges for it."""
        node = self.evaluators[evaluator["name"]] = self.node_for(
            EVALUATOR, evaluator["name"], {"level": evaluator.get("level")}
        )
        config = evaluator.get("config") or {}
        self.link_judge(config.get("llmAsAJudge") or {}, node)
        external = (config.get("codeBased") or {}).get("external") or {}
        for function in self.plan_nodes(external.get("lambdaArn")):
            _link(self.graph, node, function)

    def add_online_evaluation(self, config: Dict[str, Any]) -> None:
        """An online evaluation, linked to what it watches and uses."""
        online = self.node_for(
            ONLINE_EVAL,
            config["name"],
            {"sampling_rate": config.get("samplingRate")},
        )
        if config.get("agent") in self.runtimes:
            _link(self.graph, self.runtimes[config["agent"]], online)
        for name in config.get("evaluators") or []:
            if name in self.evaluators:
                _link(self.graph, self.evaluators[name], online)

    def link_judge(self, judge: Dict[str, Any], node: str) -> None:
        """Link an evaluator to the model that judges for it."""
        if not judge:
            return
        model = judge.get("model")
        model = model if isinstance(model, str) and _MODEL_ID.match(model) else None
        used = _model_node(self.tfdata, judge.get("modelProvider") or "Bedrock", model)
        if used:
            _link(self.graph, node, used)

    def add_knowledge_bases(self) -> None:
        for base in _named(self.project.get("knowledgeBases")):
            sources = [s for s in base.get("dataSources") or [] if isinstance(s, dict)]
            node = self.node_for(
                KNOWLEDGE_BASE,
                base["name"],
                {"data_sources": [s.get("type") for s in sources]},
            )
            for source in sources:
                uri = source.get("uri")
                if isinstance(uri, str) and uri.startswith("s3://"):
                    self.link_used(uri[5:].split("/", 1)[0], node)
            if base.get("gateway") in self.gateways:
                _link(self.graph, node, self.gateways[base["gateway"]])

    def add_harnesses_and_bundles(self) -> None:
        for harness in _named(self.project.get("harnesses")):
            self.node_for(HARNESS, harness["name"], {})
        for bundle in _named(self.project.get("configBundles")):
            components = sorted((bundle.get("components") or {}).keys())
            node = self.node_for(
                CONFIG_BUNDLE, bundle["name"], {"components": components}
            )
            self.use_key(node, bundle.get("kmsKeyArn"), bundle["name"])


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
    # Schema paths in the file are relative to the project folder, the one
    # holding agentcore/
    folder = path.parent.parent if path.parent.name == "agentcore" else path.parent
    added = _ProjectReader(tfdata, project, folder).read()
    if added:
        message = f"\nAdded {len(added)} AgentCore part(s) from {path}"
        click.echo(click.style(message, fg="white", bold=True))
        for node in added:
            click.echo(f"   {node}")
    return tfdata


def _runtime_protocol(meta: Dict[str, Any]) -> Any:
    """Protocol of a runtime, from agentcore.json or its Terraform block."""
    protocol = meta.get("protocol")
    if isinstance(protocol, str):
        return protocol
    configs = meta.get("protocol_configuration") or [{}]
    first = configs[0] if isinstance(configs, list) and configs else {}
    return first.get("server_protocol") if isinstance(first, dict) else None


def _protocol_label(kind: str, meta: Dict[str, Any]) -> Optional[str]:
    """What a gateway or runtime speaks, as its label says it, or None."""
    if kind == GATEWAY:
        return "MCP" if str(meta.get("protocol_type")).upper() == "MCP" else None
    if kind != RUNTIME:
        return None
    text = _PROTOCOL_LABELS.get(str(_runtime_protocol(meta)).upper())
    return "MCP tool" if text and meta.get("mcp_tool") else text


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
        text = _protocol_label(kind, meta)
        if text:
            pretty = helpers.pretty_name(node).replace("\n", " ")
            _label(tfdata, node, f"{pretty} ({text})")
        if kind == TARGET:
            endpoint = _find_key(meta.get("target_configuration"), "endpoint")
            host = _host(endpoint)
            if host:
                server = _outside(tfdata, f"MCP server {host}", {"host": host})
                _link(graph, node, server)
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
