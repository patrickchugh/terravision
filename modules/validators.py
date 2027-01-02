"""Validation functions for TerraVision inputs.

This module provides validation for source paths, plan files, graph files,
and cross-input consistency checks.
"""

import json
import os
import sys
from typing import Any, Dict, List, NoReturn, Optional

import click

import modules.helpers as helpers
import modules.tgwrapper as tgwrapper


def validate_source(source: str) -> None:
    """Validate source input before processing.

    Args:
        source: Source path (folder, git URL, or JSON file)

    Raises:
        SystemExit: If source is invalid
    """
    src = source
    if src.endswith(".tf"):
        click.echo(
            click.style(
                "\nERROR: You have passed a .tf file as source. Please pass a folder containing .tf files or a git URL.\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)
    # Check if source looks like a local path (not a URL or JSON file)
    if (
        not helpers.is_graph_json_source(src)
        and not helpers.check_for_domain(src)
        and not src.startswith("git::")
        and not os.path.exists(src)
    ):
        click.echo(
            click.style(
                f"\nERROR: Source directory not found: {src}\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)


def validate_planfile(planfile: str) -> dict:
    """Load and validate a Terraform plan JSON file.

    Args:
        planfile: Path to the plan JSON file

    Returns:
        Parsed plan data dictionary

    Raises:
        SystemExit: If the file is invalid
    """
    try:
        with open(planfile, "r") as f:
            first_bytes = f.read(4)
            f.seek(0)
            # Detect binary .tfplan file
            if not first_bytes.strip().startswith("{"):
                click.echo(
                    click.style(
                        "\nERROR: File is not valid JSON. If this is a binary .tfplan file, "
                        f"convert it with: {helpers.get_tf_binary()} show -json tfplan.bin > plan.json\n",
                        fg="red",
                        bold=True,
                    )
                )
                sys.exit(1)
            plandata = json.load(f)
    except json.JSONDecodeError as e:
        click.echo(
            click.style(
                f"\nERROR: File is not valid JSON: {e}\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)

    if "resource_changes" not in plandata:
        click.echo(
            click.style(
                "\nERROR: Not a Terraform plan JSON. Missing 'resource_changes' key. "
                f"Generate with: {helpers.get_tf_binary()} show -json tfplan.bin > plan.json\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)

    if len(plandata["resource_changes"]) == 0:
        click.echo(
            click.style(
                "\nERROR: No resources found in plan. The plan contains zero resource changes.\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)

    format_version = plandata.get("format_version", "")
    if format_version and not format_version.startswith("1."):
        click.echo(
            click.style(
                f"WARNING: Unrecognized plan format version '{format_version}'. "
                "Proceeding with best-effort processing.",
                fg="yellow",
            )
        )

    return plandata


def _first_managed_resource(tfdata: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The first resource in the plan that is not a data source."""
    for rc in tfdata.get("tf_resources_created", []):
        if rc.get("mode") == "managed":
            return rc
    return None


def _source_resource_types(all_resource: Dict[str, Any]) -> List[str]:
    """Resource type names in the source, in the order its files list them.

    all_resource keys are file paths, so the types come from the nested
    structure: {filepath: [{"aws_vpc": {...}}, ...]}
    """
    return [
        resource_type
        for resource_list in all_resource.values()
        if isinstance(resource_list, list)
        for item in resource_list
        if isinstance(item, dict)
        for resource_type in item
    ]


def _exit_different_projects(reason: str) -> NoReturn:
    """Stop because the plan, graph and source do not belong together."""
    click.echo(
        click.style(
            f"\nERROR: Inputs appear to be from different projects. {reason}\n",
            fg="red",
            bold=True,
        )
    )
    sys.exit(1)


def validate_consistency(tfdata: Dict[str, Any]) -> None:
    """Validate consistency across plan, graph, and source inputs.

    Performs two lightweight checks per FR-014:
    1. Provider prefix matches across plan resources and source resources
    2. First managed resource in plan exists in graph and source

    Args:
        tfdata: Terraform data dictionary with plan, graph, and source data

    Raises:
        SystemExit: If consistency checks fail
    """
    first_managed = _first_managed_resource(tfdata)
    if not first_managed:
        return
    first_resource = first_managed["address"]
    first_resource_type = first_managed["type"]
    if not first_resource:
        return

    # Check 1: Provider prefix from plan matches source resources
    prefix = first_resource_type.split("_")[0] + "_"
    all_resource = tfdata.get("all_resource", {})
    if all_resource and not any(
        name.startswith(prefix) for name in _source_resource_types(all_resource)
    ):
        _exit_different_projects(
            f"Plan resources use '{prefix}' prefix but source directory "
            f"contains no matching resource types."
        )

    # Check 2: First plan resource exists in graph
    graphdict = tfdata.get("graphdict", {})
    short_name = first_resource.split(".")[-1]
    if graphdict and not any(first_resource in k or short_name in k for k in graphdict):
        _exit_different_projects(
            f"Plan resource '{first_resource}' not found in graph."
        )


def is_terragrunt_source(source: str) -> dict:
    """Check if a source directory is a Terragrunt project.

    Args:
        source: Path to the source directory.

    Returns:
        Dict with keys: is_terragrunt, is_multi_module, child_modules.
    """
    if not os.path.isdir(source):
        return {"is_terragrunt": False, "is_multi_module": False, "child_modules": []}
    return tgwrapper.detect_terragrunt(source)


def validate_pregenerated_inputs(planfile: str, graphfile: str, source: str) -> None:
    """Validate that all required inputs are provided for pre-generated mode.

    Args:
        planfile: Path to plan JSON file
        graphfile: Path to graph DOT file
        source: Source path (folder or git URL)

    Raises:
        SystemExit: If required inputs are missing or invalid
    """
    if graphfile and not planfile:
        click.echo(
            click.style(
                "\nERROR: --graphfile requires --planfile.\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)
    if planfile and not graphfile:
        click.echo(
            click.style(
                "\nERROR: --planfile requires --graphfile and --source.\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)
    if planfile and (not source or source == "."):
        click.echo(
            click.style(
                "\nERROR: --planfile requires --graphfile and --source.\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)
    if planfile and helpers.is_graph_json_source(source):
        click.echo(
            click.style(
                "\nERROR: --source must be a directory when using --planfile.\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)
    if planfile and not os.path.isfile(planfile):
        click.echo(
            click.style(
                f"\nERROR: Plan file not found: {planfile}\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)
    if graphfile and not os.path.isfile(graphfile):
        click.echo(
            click.style(
                f"\nERROR: Graph file not found: {graphfile}\n",
                fg="red",
                bold=True,
            )
        )
        sys.exit(1)
