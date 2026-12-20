"""The config-driven handler rules (constitution CO-005.1 to CO-013).

Diagram behaviour is config first: existing constants, then transformers
(Pure Config-Driven), then Hybrid, then Pure Function. These tests make the
rules checkable instead of a convention to remember:

- every handler config states its level at the start of its description,
  and the level matches what the entry holds (CO-011);
- every handler function, Hybrid or Pure Function, explains in a
  "Why not config-driven:" paragraph of its docstring which config options
  fall short and why (CO-009);
- the transformer library stays near its intended size (CO-013).

See AGENTS.md, "Before Changing What the Diagram Draws".
"""

import importlib
import inspect

import pytest

from modules import resource_transformers

CLOUDS = ("aws", "azure", "gcp")
LEVELS = ("Pure Config-Driven", "Hybrid", "Pure Function")
JUSTIFICATION = "Why not config-driven:"

# Handler functions written before this test, still to be converted to
# config or justified (the 0.60.0 audit). This list may only shrink: a new
# function must carry its justification from the start.
NOT_YET_JUSTIFIED = {
    "aws:aws_handle_agentcore_gateway_targets",
    "aws:aws_handle_autoscaling",
    "aws:aws_handle_ecs",
    "aws:aws_handle_efs",
    "aws:aws_handle_eks",
    "aws:aws_handle_lambda_event_source_mapping",
    "aws:aws_handle_lb",
    "aws:aws_handle_s3_cross_region_grouping",
    "aws:aws_handle_sg",
    "aws:aws_handle_vpc_region_grouping",
    "aws:aws_handle_waf_associations",
    "aws:aws_prepare_subnet_az_metadata",
    "aws:expand_autoscaling_groups_to_subnets",
    "aws:handle_cf_origins",
    "aws:helm_release_handler",
    "azure:azure_handle_entra",
    "azure:azure_handle_local_network_gateway",
    "azure:azure_handle_nsg",
    "azure:azure_handle_permission_links",
    "azure:azure_handle_resource_group",
    "azure:azure_handle_subnet",
    "azure:azure_handle_vmss",
    "azure:azure_handle_vnet",
    "gcp:gcp_group_load_balancer_components",
    "gcp:gcp_link_igms_to_subnet_zones",
    "gcp:gcp_move_templates_to_region",
    "gcp:gcp_prepare_subnet_region_metadata",
    "gcp:gcp_prepare_zone_metadata",
}

# CO-013: about 30 operations. Raise only with a reused pattern (CO-010).
MAX_TRANSFORMERS = 30


def _entries():
    for cloud in CLOUDS:
        configs = importlib.import_module(
            f"modules.config.resource_handler_configs_{cloud}"
        ).RESOURCE_HANDLER_CONFIGS
        for pattern, config in configs.items():
            yield cloud, pattern, config


def _level(config):
    transforms = bool(config.get("transformations"))
    function = bool(config.get("additional_handler_function"))
    if transforms and function:
        return "Hybrid"
    if transforms:
        return "Pure Config-Driven"
    if function:
        return "Pure Function"
    return None


@pytest.mark.parametrize(
    "cloud, pattern, config",
    list(_entries()),
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_description_states_the_handler_level(cloud, pattern, config):
    level = _level(config)
    if level is None:
        pytest.skip("placeholder entry with nothing to run")
    description = config.get("description", "")
    assert description.startswith(f"{level}:"), (
        f"{cloud} {pattern}: description must start with '{level}:' "
        f"(CO-011), got {description[:60]!r}"
    )


def _functions():
    for cloud, pattern, config in _entries():
        name = config.get("additional_handler_function")
        if name:
            yield cloud, name


def test_every_handler_function_says_why_config_was_not_enough():
    missing = set()
    for cloud, name in _functions():
        module = importlib.import_module(f"modules.resource_handlers_{cloud}")
        function = getattr(module, name, None)
        assert function is not None, f"{cloud}: {name} is configured but missing"
        if JUSTIFICATION not in (inspect.getdoc(function) or ""):
            missing.add(f"{cloud}:{name}")
    new = missing - NOT_YET_JUSTIFIED
    assert not new, (
        f"Handler functions without a '{JUSTIFICATION}' paragraph (CO-009): "
        f"{sorted(new)}. Use existing config constants or transformers if "
        "they can do the job; otherwise say why in the docstring."
    )


def test_the_not_yet_justified_list_only_shrinks():
    """A function converted to config or justified leaves the list."""
    configured = {f"{cloud}:{name}" for cloud, name in _functions()}
    justified = set()
    for entry in NOT_YET_JUSTIFIED & configured:
        cloud, name = entry.split(":")
        module = importlib.import_module(f"modules.resource_handlers_{cloud}")
        if JUSTIFICATION in (inspect.getdoc(getattr(module, name)) or ""):
            justified.add(entry)
    stale = (NOT_YET_JUSTIFIED - configured) | justified
    assert not stale, f"Remove from NOT_YET_JUSTIFIED: {sorted(stale)}"


def test_transformer_library_stays_small():
    public = [
        name
        for name, member in inspect.getmembers(
            resource_transformers, inspect.isfunction
        )
        if member.__module__ == resource_transformers.__name__
        and not name.startswith("_")
        and name != "apply_transformation_pipeline"
    ]
    assert len(public) <= MAX_TRANSFORMERS, sorted(public)
