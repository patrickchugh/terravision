#!/usr/bin/env python
from typing import Any, Callable, Dict, List, Optional, Type
import json
import sys
import traceback
import click
import yaml

import modules.agentcore_project as agentcore_project
import modules.annotations as annotations
import modules.drawing as drawing
import modules.graphmaker as graphmaker
import modules.gitlibs as gitlibs
import modules.html_renderer as html_renderer
import modules.helpers as helpers
import modules.interpreter as interpreter
import modules.tfwrapper as tfwrapper
import modules.tgwrapper as tgwrapper
import modules.resource_handlers as resource_handlers
import modules.llm as llm
import modules.security_scan as security_scan
import modules.state_reader as state_reader
import modules.validators as validators
import modules.fileparser as fileparser
from modules.config_loader import load_config
from modules.provider_detector import detect_providers
from importlib.metadata import version

__version__ = version("terravision")


class ColorHelpMixin:
    """Mixin to colorize Click help output."""

    def format_help(self, ctx, formatter):
        tmp_formatter = click.HelpFormatter()
        super().format_help(ctx, tmp_formatter)
        raw = tmp_formatter.getvalue()
        in_commands = False
        for line in raw.splitlines(True):
            if line.startswith("Usage:"):
                formatter.write(click.style(line, fg="cyan", bold=True))
                in_commands = False
            elif line.startswith("Commands:"):
                formatter.write(click.style(line, fg="yellow", bold=True))
                in_commands = True
            elif line.startswith("Options:"):
                formatter.write(click.style(line, fg="yellow", bold=True))
                in_commands = False
            elif line.strip().startswith("--") or (
                in_commands and line.startswith("  ") and line.strip()
            ):
                stripped = line.lstrip()
                indent = line[: len(line) - len(stripped)]
                parts = stripped.split("  ", 1)
                if len(parts) == 2:
                    formatter.write(
                        indent + click.style(parts[0], fg="green") + "  " + parts[1]
                    )
                else:
                    formatter.write(indent + click.style(stripped, fg="green"))
            else:
                formatter.write(line)


class ColorGroup(ColorHelpMixin, click.Group):
    """Click Group with colorized help."""

    pass


class ColorCommand(ColorHelpMixin, click.Command):
    pass


def my_excepthook(exc_type: type, exc_value: BaseException, exc_traceback: Any) -> None:
    """Quiet exception hook used when --debug is OFF.

    Prints a single-line error without a stack trace. With --debug ON we
    leave Python's default hook in place so users get a full traceback.
    """
    click.echo(click.style(f"\nERROR: {exc_value}", fg="red", bold=True), err=True)


def _install_excepthook(debug: bool) -> None:
    """Install the user-friendly excepthook unless --debug is set."""
    if not debug:
        sys.excepthook = my_excepthook


def _safe_compile_tfdata(
    debug: bool,
    source: str,
    varfile: tuple,
    workspace: str,
    annotate: str = "",
    planfile: str = "",
    graphfile: str = "",
    upgrade: bool = False,
    aibackend: str = "",
    mockcreds: bool = False,
) -> Dict[str, Any]:
    """Run compile_tfdata with TerravisionError handling.

    On a TerravisionError, prints the message and (when --debug) writes
    whatever partial tfdata was built to tfdata.json so the failure can be
    diagnosed offline. Exits with status 1.
    """
    try:
        return compile_tfdata(
            source,
            varfile,
            workspace,
            debug,
            annotate,
            planfile,
            graphfile,
            upgrade,
            aibackend=aibackend,
            mockcreds=mockcreds,
        )
    except helpers.TerravisionError as e:
        if debug:
            traceback.print_exc()
        click.echo(click.style(f"\nERROR: {e}", fg="red", bold=True), err=True)
        if debug and e.tfdata is not None:
            try:
                helpers.export_tfdata(e.tfdata)
            except Exception as dump_err:
                click.echo(
                    click.style(
                        f"\nWARNING: Could not write tfdata.json: {dump_err}",
                        fg="yellow",
                    ),
                    err=True,
                )
        sys.exit(1)


def _show_banner() -> None:
    """Display TerraVision ASCII banner."""
    banner = (
        " _____                          _     _             \n"
        "/__   \\___ _ __ _ __ __ ___   _(_)___(_) ___  _ __  \n"
        "  / /\\/ _ \\ '__| '__/ _` \\ \\ / / / __| |/ _ \\| '_ \\ \n"
        " / / |  __/ |  | | | (_| |\\ V /| \\__ \\ | (_) | | | |\n"
        " \\/   \\___|_|  |_|  \\__,_| \\_/ |_|___/_|\\___/|_| |_|\n"
    )
    click.echo("\n")
    click.echo(click.style(banner, fg="cyan", bold=True))
    click.echo()


def _enrich_graph_data(
    tfdata: Dict[str, Any], debug: bool, already_processed: bool
) -> Dict[str, Any]:
    """Enrich graph data with relationships and transformations.

    Args:
        tfdata: Terraform data dictionary
        debug: Enable debug mode
        already_processed: Whether data was already processed

    Returns:
        Enriched tfdata dictionary
    """
    steps = [
        annotations.use_internal_names,
        interpreter.prefix_module_names,
        lambda t: interpreter.resolve_all_variables(t, debug, already_processed),
        resource_handlers.handle_special_cases,
        graphmaker.inject_data_source_nodes,
        graphmaker.add_relations,
        agentcore_project.inject_agentcore_project,
        graphmaker.consolidate_nodes,
        annotations.add_annotations,
        graphmaker.detect_and_set_counts,
        graphmaker.handle_special_resources,
        graphmaker.handle_variants,
        graphmaker.create_multiple_resources,
        graphmaker.cleanup_cross_subnet_connections,
        graphmaker.reverse_relations,
        helpers.find_bidirectional_links,
        resource_handlers.match_resources,
        graphmaker.handle_numbered_resources,
        graphmaker.drop_links_to_unnumbered_names,
        annotations.add_entry_points,
        graphmaker.group_repeated_types,
        graphmaker.place_annotation_groups,
    ]
    # A run that has gone wrong stops with an error naming the step, instead
    # of working for hours (TV_TIMEOUT_MINUTES)
    progress: Dict[str, Any] = {"tfdata": tfdata}
    with helpers.time_limit(progress):
        for step in steps:
            name = getattr(step, "__name__", "")
            progress["step"] = "resolve_all_variables" if name == "<lambda>" else name
            tfdata = step(tfdata)
            progress["tfdata"] = tfdata

    return tfdata


def _print_graph_debug(outputdict: Dict[str, Any], title: str) -> None:
    """Print formatted graph dictionary for debugging.

    Args:
        outputdict: Dictionary to print
        title: Title to display
    """
    click.echo(click.style(f"\n{title}:\n", fg="white", bold=True))
    click.echo(json.dumps(outputdict, indent=4, sort_keys=True))


def _load_saved_graph(source: str, annotate: str) -> Dict[str, Any]:
    """Load a graph (.tvg.json) or replay (tfdata.json) with its annotations."""
    tfdata = tfwrapper.load_json_source(source)
    is_replay = "all_resource" in tfdata
    if annotate and is_replay:
        # A tfdata.json replay carries the annotations of the run that
        # wrote it; a file given now replaces them (issue #375)
        with open(annotate, "r", encoding="utf-8") as file:
            click.echo(f"  Will use architecture annotation file : {file.name} \n")
            tfdata["annotations"] = yaml.safe_load(file) or {}
    elif annotate:
        tfdata["annotations"] = annotations.load_graph_annotations(
            annotate, tfdata["graphdict"]
        )
        for warning in annotations.apply_edge_labels(
            tfdata, tfdata["annotations"].get("connect")
        ) + annotations.apply_attribute_updates(
            tfdata, tfdata["annotations"].get("update")
        ):
            click.echo(click.style(f"  WARNING: {warning}", fg="yellow"))
    if not is_replay:
        # Two nodes listing each other draw as one line with arrowheads
        # at both ends, as they do when drawn from Terraform
        tfdata["bidirectional_edges"] = helpers.mutual_pairs(tfdata["graphdict"])
        _print_graph_debug(tfdata["graphdict"], "Loaded JSON graphviz dictionary")
    return tfdata


def _plan_terragrunt(
    detection: Dict[str, Any],
    source: str,
    varfile: List[str],
    workspace: str,
    debug: bool,
    upgrade: bool,
) -> Dict[str, Any]:
    """Plan a Terragrunt source, all its modules or the one it holds."""
    is_multi = detection["is_multi_module"]
    n = len(detection["child_modules"])
    mode = f"multi-module, {n} child modules" if is_multi else "single-module"
    click.echo(
        click.style(
            f"\nTerragrunt detected ({mode})\n",
            fg="cyan",
            bold=True,
        )
    )
    plan = tgwrapper.tg_run_all_plan if is_multi else tgwrapper.tg_initplan
    return plan(source, varfile, workspace, debug, upgrade)


def _read_terragrunt_source(
    tfdata: Dict[str, Any], varfile: List[str], annotate: str, debug: bool
) -> Dict[str, Any]:
    """Continue a Terragrunt plan: graph building and source parsing."""
    tfdata = tfwrapper.tf_makegraph(tfdata, debug)
    # For multi-module: inject cross-module refs now that meta_data is populated
    dep_info = tfdata.pop("_tg_dependency_info", None)
    if dep_info:
        tfdata = tgwrapper._inject_dependency_refs(
            tfdata,
            dep_info["per_module_deps"],
            dep_info["per_module_resources"],
            dep_info["source_root"],
        )
    codepath = tfdata["codepath"]
    if isinstance(codepath, str):
        codepath = [codepath]
    tfdata = fileparser.read_tfsource(codepath, varfile, annotate, tfdata)
    if debug:
        helpers.export_tfdata(tfdata)
    return tfdata


def _detect_cloud_provider(tfdata: Dict[str, Any]) -> None:
    """Detect the cloud provider and store it in tfdata (multi-cloud support)."""
    try:
        provider_detection = detect_providers(tfdata)
        tfdata["provider_detection"] = provider_detection
        click.echo(
            click.style(
                f"\nDetected cloud provider: {provider_detection['primary_provider'].upper()} "
                f"({provider_detection['resource_counts'][provider_detection['primary_provider']]} resources)\n",
                fg="cyan",
                bold=True,
            )
        )
    except Exception as e:
        raise helpers.TerravisionError(
            f"Failed to detect cloud provider: {e}", tfdata=tfdata
        )


def _enrich_or_report(
    tfdata: Dict[str, Any], debug: bool, already_processed: bool
) -> Dict[str, Any]:
    """Enrich the graph, showing it before and after.

    Crash-reporting boundary: converts unexpected bugs into a
    TerravisionError carrying the state at the failure point, so
    --debug runs get a traceback plus a replayable tfdata.json.
    """
    _print_graph_debug(tfdata["graphdict"], "Terraform JSON graph dictionary")
    try:
        tfdata = _enrich_graph_data(tfdata, debug, already_processed)
    except helpers.TerravisionError:
        raise
    except Exception as e:
        raise helpers.TerravisionError(
            f"Unexpected error while enriching the resource graph: {e}\n"
            "This is likely a TerraVision bug. Please re-run with --debug "
            "and open a GitHub issue attaching the traceback and the "
            "tfdata.json replay file.",
            tfdata=tfdata,
        ) from e
    tfdata["graphdict"] = helpers.sort_graphdict(tfdata["graphdict"])
    _print_graph_debug(tfdata["graphdict"], "Enriched graphviz dictionary")
    return tfdata


def _add_ai_annotations(
    tfdata: Dict[str, Any], source: str, aibackend: str, already_processed: bool
) -> Dict[str, Any]:
    """Apply new AI annotations, or the ones an earlier run saved."""
    ai_dict = None
    if aibackend:
        ai_dict = llm.generate_ai_annotations(
            tfdata,
            aibackend,
            source_dir=source if isinstance(source, str) else None,
            output_dir=None,
        )
    # Without fresh AI output (no --ai-annotate, or the model call failed),
    # a saved terravision.ai.yml from an earlier run applies instead, at
    # the lowest precedence. It was loaded but never applied (issue #214).
    # Replays (tfdata.json) are left as they were captured, to reproduce
    # the original run.
    if not already_processed:
        ai_dict = ai_dict or tfdata.get("ai_annotations")
    if ai_dict:
        tfdata = annotations.apply_ai_annotations(tfdata, ai_dict)
    return tfdata


def compile_tfdata(
    source: str,
    varfile: List[str],
    workspace: str,
    debug: bool,
    annotate: str = "",
    planfile: str = "",
    graphfile: str = "",
    upgrade: bool = False,
    aibackend: str = "",
    mockcreds: bool = False,
) -> Dict[str, Any]:
    """Compile Terraform data from source files into enriched graph dictionary.

    Args:
        source: Source path (folder, git URL, or JSON file)
        varfile: List of paths to .tfvars files
        workspace: Terraform workspace name
        debug: Enable debug output and export tracedata
        annotate: Path to custom annotations YAML file
        planfile: Path to pre-generated Terraform plan JSON file
        graphfile: Path to pre-generated Terraform graph DOT file
        aibackend: Optional AI backend ("ollama" / "bedrock" / "restapi")
            for AI annotation generation. Empty string disables AI.

    Returns:
        Enriched tfdata dictionary with graphdict and metadata
    """
    already_processed = False
    gitlibs.start_run()
    if planfile:
        validators.validate_pregenerated_inputs(planfile, graphfile, source)
        tfdata = tfwrapper.process_pregenerated_source(
            planfile, graphfile, source, annotate, debug
        )
    elif helpers.is_graph_json_source(source):
        validators.validate_source(source)
        tfdata = _load_saved_graph(source, annotate)
        already_processed = True
    else:
        validators.validate_source(source)
        # Check for Terragrunt source before falling back to Terraform
        tg_detection = validators.is_terragrunt_source(source)
        if tg_detection["is_terragrunt"]:
            tfdata = _plan_terragrunt(
                tg_detection, source, varfile, workspace, debug, upgrade
            )
            tfdata = _read_terragrunt_source(tfdata, varfile, annotate, debug)
        else:
            tfdata = tfwrapper.process_terraform_source(
                source, varfile, workspace, annotate, debug, upgrade, mockcreds
            )

    # A graph file is drawn as it is
    if "all_resource" not in tfdata:
        return tfdata
    if "provider_detection" not in tfdata:
        _detect_cloud_provider(tfdata)
    tfdata = _enrich_or_report(tfdata, debug, already_processed)
    return _add_ai_annotations(tfdata, source, aibackend, already_processed)


def _warn_of_unused_options(planfile: str, workspace: str, varfile: tuple) -> None:
    """Say which options a pre-generated plan makes no use of."""
    if planfile and (workspace != "default" or varfile):
        click.echo(
            click.style(
                "WARNING: --workspace and --varfile are ignored when --planfile is provided.",
                fg="yellow",
            )
        )


def _outfile_for_provider(outfile: str, tfdata: Dict[str, Any]) -> str:
    """Output filename with the detected provider at its end."""
    if not tfdata.get("provider_detection"):
        return outfile
    provider = tfdata["provider_detection"].get("primary_provider", "aws")
    if outfile.endswith(f"-{provider}"):
        return outfile
    return f"{outfile}-{provider}"


def _attach_or_stop(
    attach: Callable[[Dict[str, Any], str], List[str]],
    tfdata: Dict[str, Any],
    option: str,
    error: Type[Exception],
) -> None:
    """Add what an option asks for to the diagram, or stop on its *error*."""
    try:
        for message in attach(tfdata, option):
            # Information, not a warning: cyan like the tips, not yellow
            click.echo(click.style(f"\n{message}", fg="cyan"))
    except error as err:
        click.echo(click.style(f"\nERROR: {err}", fg="red", bold=True))
        sys.exit(1)


def preflight_check(
    ai_backend: Optional[str] = None,
    engine: str = "auto",
    needs_terraform: bool = True,
) -> None:
    """Check required dependencies and Terraform/OpenTofu version compatibility.

    Args:
        ai_backend: AI backend to validate ('ollama', 'bedrock', or 'restapi')
        engine: Infra engine to use: 'terraform', 'tofu', or 'auto' (detect).
        needs_terraform: False when the source is a pre-built graph JSON or a
            pre-generated plan, in which case Terraform is never invoked and
            need not be installed. Only Graphviz (dot, gvpr) and Git are
            required to render.
    """
    click.echo(click.style("\nPreflight check..", fg="white", bold=True))
    helpers.set_tf_binary(engine)
    helpers.check_dependencies(needs_terraform=needs_terraform)
    if needs_terraform:
        helpers.check_terraform_version()
    else:
        click.echo(
            "  Graph JSON or pre-generated plan: Terraform not required, skipping version check"
        )

    if ai_backend:
        backend_lower = ai_backend.lower()
        if backend_lower == "ollama":
            # OLLAMA_HOST is provider-agnostic; pulled from default config.
            default_config = load_config("aws")
            llm.check_ollama_server(default_config.OLLAMA_HOST)
        elif backend_lower == "bedrock":
            # The check reports rather than exits, so that callers who only
            # want to know can ask; aborting the run is this caller's job.
            if not llm.check_bedrock_credentials():
                sys.exit(1)
        elif backend_lower == "restapi":
            llm.check_restapi_endpoint()

    click.echo("\n")


@click.version_option(version=__version__, prog_name="terravision")
@click.group(cls=ColorGroup, invoke_without_command=True)
@click.pass_context
def cli(ctx) -> None:
    """TerraVision generates professional cloud architecture diagrams from Terraform HCL code or a JSON graph dictionary.

    For help with a specific command type:
    terravision [COMMAND] --help
    """
    if not ctx.invoked_subcommand:
        _show_banner()
        click.echo(ctx.get_help())


@cli.command(cls=ColorCommand)
@click.option(
    "--debug",
    is_flag=True,
    default=False,
    help="Dump exception tracebacks, creates tfdata.json replay file",
)
@click.option(
    "--source",
    default=".",
    help="Source files location (Git URL, Folder or .JSON file)",
)
@click.option(
    "--workspace",
    multiple=False,
    default="default",
    help="The Terraform workspace to initialise",
)
@click.option(
    "--varfile",
    multiple=True,
    default=[],
    help="Path to .tfvars variables file (can be specified multiple times)",
)
@click.option(
    "--outfile",
    default="architecture",
    help="Filename for output diagram (default architecture.dot.png)",
)
@click.option(
    "--format", default="png", help="Output format(png, svg, pdf, jpg, drawio etc.)"
)
@click.option(
    "--show", is_flag=True, default=False, help="Show diagram after generation"
)
@click.option(
    "--simplified",
    is_flag=True,
    default=False,
    help="Simplified high level services shown only",
)
@click.option("--annotate", default="", help="Path to custom annotations file (YAML)")
@click.option(
    "--ai-annotate",
    default="",
    type=click.Choice(["", "bedrock", "ollama", "restapi"], case_sensitive=False),
    help="Generate AI annotations file using the named backend (bedrock, ollama, or restapi)",
)
@click.option("--avl_classes", hidden=True)
@click.option(
    "--planfile",
    default="",
    type=click.Path(),
    help="Path to Terraform plan JSON (terraform show -json)",
)
@click.option(
    "--graphfile",
    default="",
    type=click.Path(),
    help="Path to Terraform graph DOT (terraform graph)",
)
@click.option(
    "--upgrade",
    is_flag=True,
    default=False,
    help="Run terraform init with -upgrade to update modules/providers",
)
@click.option(
    "--mockcreds",
    is_flag=True,
    default=False,
    help="Plan with placeholder credentials, for no cloud access at all (also tried automatically when credentials are missing). Data sources that look up existing resources still need real credentials, and so does Azure on macOS and Windows",
)
@click.option(
    "--engine",
    default="auto",
    envvar="TERRAVISION_ENGINE",
    type=click.Choice(["auto", "terraform", "tofu"], case_sensitive=False),
    help="Infra engine binary: 'terraform', 'tofu' (OpenTofu), or 'auto' (detect). Env: TERRAVISION_ENGINE",
)
@click.option(
    "--use-tf-names",
    is_flag=True,
    default=False,
    help="Label nodes and groups with full Terraform resource names",
)
@click.option(
    "--use-resource-names",
    is_flag=True,
    default=False,
    help="Label nodes with actual deployed resource names from Terraform plan",
)
@click.option(
    "--fontsize",
    default=None,
    type=int,
    help="Font size for resource labels in points (default: 36)",
)
@click.option(
    "--iconsize",
    default=None,
    type=int,
    help="Icon size in pixels (default: 128)",
)
@click.option(
    "--title",
    default="",
    help="Diagram title (overrides any title in annotation files)",
)
def draw(
    debug: bool,
    source: str,
    workspace: str,
    varfile: tuple,
    outfile: str,
    format: str,
    show: bool,
    simplified: bool,
    annotate: str,
    ai_annotate: str,
    avl_classes: Any,
    planfile: str,
    graphfile: str,
    upgrade: bool,
    mockcreds: bool,
    engine: str,
    use_tf_names: bool,
    use_resource_names: bool,
    fontsize: int,
    iconsize: int,
    title: str,
) -> None:
    """Draw architecture diagram from Terraform or JSON files."""
    _install_excepthook(debug)
    _show_banner()

    _warn_of_unused_options(planfile, workspace, varfile)
    preflight_check(
        ai_annotate if not planfile else None,
        engine=engine,
        needs_terraform=helpers.needs_terraform(source, planfile),
    )
    tfdata = _safe_compile_tfdata(
        debug,
        source,
        varfile,
        workspace,
        annotate,
        planfile,
        graphfile,
        upgrade,
        aibackend=ai_annotate,
        mockcreds=mockcreds,
    )

    # Strip networking groups for simplified diagrams, bridging connections
    if simplified:
        graphmaker.simplify_graphdict(tfdata)
        _print_graph_debug(tfdata["graphdict"], "Simplified graphviz dictionary")

    helpers.USE_TF_NAMES = use_tf_names
    helpers.USE_RESOURCE_NAMES = use_resource_names
    helpers._RESOURCE_ORIGINAL_META = tfdata.get("original_metadata")

    # Apply CLI size and title overrides (take precedence over YAML annotations)
    drawing.DIAGRAM_FONTSIZE = fontsize
    drawing.DIAGRAM_ICONSIZE = iconsize
    if title:
        tfdata.setdefault("annotations", {})["title"] = title

    final_outfile = _outfile_for_provider(outfile, tfdata)

    drawing.render_diagram(tfdata, show, final_outfile, format, source)
    tip = "" if simplified else helpers.simplify_tip(tfdata)
    if tip:
        click.echo(click.style(f"\nTip: {tip}", fg="cyan"))


@cli.command(cls=ColorCommand)
@click.option(
    "--debug",
    is_flag=True,
    default=False,
    help="Dump exception tracebacks, creates tfdata.json replay file",
)
@click.option(
    "--source",
    default=".",
    help="Source files location (Git URL or folder)",
)
@click.option(
    "--workspace",
    multiple=False,
    default="default",
    help="The Terraform workspace to initialise",
)
@click.option(
    "--varfile",
    multiple=True,
    default=[],
    help="Path to .tfvars variables file (can be specified multiple times)",
)
@click.option(
    "--show_services",
    is_flag=True,
    default=False,
    help="Only show unique list of cloud services actually used",
)
@click.option(
    "--outfile",
    default="architecture",
    help="Filename for output (default architecture.tvg.json; .json with --show_services)",
)
@click.option("--annotate", default="", help="Path to custom annotations file (YAML)")
@click.option(
    "--simplified",
    is_flag=True,
    default=False,
    help="Simplified high level services shown only",
)
@click.option(
    "--ai-annotate",
    default="",
    type=click.Choice(["", "bedrock", "ollama", "restapi"], case_sensitive=False),
    help="Generate AI annotations file using the named backend (bedrock, ollama, or restapi)",
)
@click.option("--avl_classes", hidden=True)
@click.option(
    "--planfile",
    default="",
    type=click.Path(),
    help="Path to Terraform plan JSON (terraform show -json)",
)
@click.option(
    "--graphfile",
    default="",
    type=click.Path(),
    help="Path to Terraform graph DOT (terraform graph)",
)
@click.option(
    "--upgrade",
    is_flag=True,
    default=False,
    help="Run terraform init with -upgrade to update modules/providers",
)
@click.option(
    "--mockcreds",
    is_flag=True,
    default=False,
    help="Plan with placeholder credentials, for no cloud access at all (also tried automatically when credentials are missing). Data sources that look up existing resources still need real credentials, and so does Azure on macOS and Windows",
)
@click.option(
    "--engine",
    default="auto",
    envvar="TERRAVISION_ENGINE",
    type=click.Choice(["auto", "terraform", "tofu"], case_sensitive=False),
    help="Infra engine binary: 'terraform', 'tofu' (OpenTofu), or 'auto' (detect). Env: TERRAVISION_ENGINE",
)
def graphdata(
    debug: bool,
    source: str,
    varfile: tuple,
    workspace: str,
    show_services: bool,
    simplified: bool,
    annotate: str,
    ai_annotate: str,
    avl_classes: Any,
    outfile: str = "graphdata.json",
    planfile: str = "",
    graphfile: str = "",
    upgrade: bool = False,
    mockcreds: bool = False,
    engine: str = "auto",
) -> None:
    """List cloud resources and relations as drawable JSON."""
    _install_excepthook(debug)
    _show_banner()

    _warn_of_unused_options(planfile, workspace, varfile)
    preflight_check(
        ai_annotate if not planfile else None,
        engine=engine,
        needs_terraform=helpers.needs_terraform(source, planfile),
    )
    tfdata = _safe_compile_tfdata(
        debug,
        source,
        varfile,
        workspace,
        annotate,
        planfile,
        graphfile,
        upgrade,
        aibackend=ai_annotate if not show_services else "",
        mockcreds=mockcreds,
    )
    if simplified:
        graphmaker.simplify_graphdict(tfdata)
    click.echo(click.style("\nFinal Output JSON Dictionary :", fg="white", bold=True))
    unique = helpers.unique_services(tfdata["graphdict"])
    # Each node in its innermost container only, as the Graph Format says
    exported = graphmaker.innermost_listings(tfdata)
    click.echo(
        json.dumps(
            exported if not show_services else unique,
            indent=4,
            sort_keys=True,
        )
    )
    if not outfile.lower().endswith(".json"):
        # A full graph is a TerraVision Graph file; a service list is not.
        outfile += ".json" if show_services else ".tvg.json"
    click.echo(f"\nExporting graph object into file {outfile}")
    with open(outfile, "w") as f:
        json.dump(
            exported if not show_services else unique,
            f,
            indent=4,
            sort_keys=True,
        )
    click.echo("\nCompleted!")


@cli.command(cls=ColorCommand)
@click.option(
    "--debug",
    is_flag=True,
    default=False,
    help="Dump exception tracebacks, creates tfdata.json replay file",
)
@click.option(
    "--source",
    default=".",
    help="Source files location (Git URL, Folder or .JSON file)",
)
@click.option(
    "--workspace",
    multiple=False,
    default="default",
    help="The Terraform workspace to initialise",
)
@click.option(
    "--varfile",
    multiple=True,
    default=[],
    help="Path to .tfvars variables file (can be specified multiple times)",
)
@click.option(
    "--outfile",
    default="architecture",
    help="Filename for output HTML diagram (default architecture.html)",
)
@click.option(
    "--show", is_flag=True, default=False, help="Open HTML in browser after generation"
)
@click.option(
    "--simplified",
    is_flag=True,
    default=False,
    help="Simplified high level services shown only",
)
@click.option("--annotate", default="", help="Path to custom annotations file (YAML)")
@click.option(
    "--planfile",
    default="",
    type=click.Path(),
    help="Path to Terraform plan JSON (terraform show -json)",
)
@click.option(
    "--graphfile",
    default="",
    type=click.Path(),
    help="Path to Terraform graph DOT (terraform graph)",
)
@click.option(
    "--upgrade",
    is_flag=True,
    default=False,
    help="Run terraform init with -upgrade to update modules/providers",
)
@click.option(
    "--mockcreds",
    is_flag=True,
    default=False,
    help="Plan with placeholder credentials, for no cloud access at all (also tried automatically when credentials are missing). Data sources that look up existing resources still need real credentials, and so does Azure on macOS and Windows",
)
@click.option(
    "--engine",
    default="auto",
    envvar="TERRAVISION_ENGINE",
    type=click.Choice(["auto", "terraform", "tofu"], case_sensitive=False),
    help="Infra engine binary: 'terraform', 'tofu' (OpenTofu), or 'auto' (detect). Env: TERRAVISION_ENGINE",
)
@click.option(
    "--format",
    hidden=True,
    default="",
)
@click.option(
    "--ai-annotate",
    default="",
    type=click.Choice(["", "bedrock", "ollama", "restapi"], case_sensitive=False),
    help="Generate AI annotations file using the named backend (bedrock, ollama, or restapi)",
)
@click.option("--avl_classes", hidden=True)
@click.option(
    "--use-tf-names",
    is_flag=True,
    default=False,
    help="Label nodes with full Terraform resource names and append them to cluster labels",
)
@click.option(
    "--use-resource-names",
    is_flag=True,
    default=False,
    help="Label nodes with actual deployed resource names from Terraform plan",
)
@click.option(
    "--fontsize",
    default=None,
    type=int,
    help="Font size for resource labels in points (default: 36)",
)
@click.option(
    "--iconsize",
    default=None,
    type=int,
    help="Icon size in pixels (default: 128)",
)
@click.option(
    "--title",
    default="",
    help="Diagram title (overrides any title in annotation files)",
)
@click.option(
    "--state",
    "statefile",
    default="",
    type=click.Path(),
    help="Terraform state (terraform show -json, or terraform state pull) to show deployed values in the details panel; secrets are redacted",
)
@click.option(
    "--security",
    default="",
    type=click.Choice(["", "auto", "checkov", "trivy"], case_sensitive=False),
    help="Run a security scanner on the plan and show its findings on the diagram: auto (Checkov, else Trivy), checkov or trivy",
)
def visualise(
    debug: bool,
    source: str,
    workspace: str,
    varfile: tuple,
    outfile: str,
    show: bool,
    simplified: bool,
    annotate: str,
    planfile: str,
    graphfile: str,
    upgrade: bool,
    mockcreds: bool,
    engine: str,
    format: str,
    ai_annotate: str,
    avl_classes: Any,
    use_tf_names: bool,
    use_resource_names: bool,
    fontsize: int,
    iconsize: int,
    title: str,
    statefile: str,
    security: str,
) -> None:
    """Generate interactive HTML architecture diagram"""
    if helpers.is_graph_file_source(source):
        click.echo(
            click.style(
                f"\nERROR: {helpers.VISUALISE_GRAPH_FILE_ERROR}", fg="red", bold=True
            )
        )
        sys.exit(1)
    _install_excepthook(debug)
    _show_banner()

    # Warn about inapplicable flags
    if format:
        click.echo(
            click.style(
                "WARNING: --format is not applicable to the visualise command. HTML is the only output format.",
                fg="yellow",
            )
        )
    _warn_of_unused_options(planfile, workspace, varfile)

    preflight_check(
        ai_annotate if not planfile else None,
        engine=engine,
        needs_terraform=helpers.needs_terraform(source, planfile),
    )
    tfdata = _safe_compile_tfdata(
        debug,
        source,
        varfile,
        workspace,
        annotate,
        planfile,
        graphfile,
        upgrade,
        aibackend=ai_annotate,
        mockcreds=mockcreds,
    )

    # Strip networking groups for simplified diagrams
    if simplified:
        graphmaker.simplify_graphdict(tfdata)

    helpers.USE_TF_NAMES = use_tf_names
    helpers.USE_RESOURCE_NAMES = use_resource_names
    helpers._RESOURCE_ORIGINAL_META = tfdata.get("original_metadata")

    # Apply CLI size and title overrides (take precedence over YAML annotations)
    drawing.DIAGRAM_FONTSIZE = fontsize
    drawing.DIAGRAM_ICONSIZE = iconsize
    if title:
        tfdata.setdefault("annotations", {})["title"] = title

    final_outfile = _outfile_for_provider(outfile, tfdata)

    if statefile:
        _attach_or_stop(
            state_reader.attach_state, tfdata, statefile, state_reader.StateError
        )

    if security:
        click.echo(click.style("\nRunning security scan...", fg="white", bold=True))
        _attach_or_stop(
            security_scan.attach_findings, tfdata, security, security_scan.ScanError
        )

    html_renderer.render_html(tfdata, show, final_outfile, source)


@cli.command(cls=ColorCommand)
@click.option(
    "--transport",
    default="stdio",
    type=click.Choice(["stdio"], case_sensitive=False),
    help="MCP transport to serve on (stdio launches as a local subprocess)",
)
@click.option(
    "--output-dir",
    default="",
    type=click.Path(),
    help="Directory for generated diagrams (default: current directory)",
)
def mcp(transport: str, output_dir: str) -> None:
    """Run as an MCP server so AI agents can call TerraVision.

    Exposes one tool per command (graphdata, draw, visualise) over the Model
    Context Protocol. Intended to be launched by an MCP client, not run by
    hand: it speaks JSON-RPC on stdin/stdout and produces no terminal output.

    Requires the optional 'mcp' dependency:
    pipx inject terravision mcp   (or: pip install "terravision[mcp]")
    """
    # No banner and no echo here: under the stdio transport this process's
    # stdout is the JSON-RPC channel.
    try:
        from modules import mcp_server
    except ImportError as e:
        # pipx is the installation method the docs recommend, and `pip
        # install` inside a pipx-managed environment does not work, so lead
        # with the pipx form.
        raise click.ClickException(
            "The MCP server needs the optional 'mcp' dependency.\n"
            "  If you installed with pipx:  pipx inject terravision mcp\n"
            '  If you installed with pip:   pip install "terravision[mcp]"\n'
            f"  ({e})"
        )

    from modules.mcp_service import McpServiceError

    try:
        mcp_server.serve(transport=transport, output_dir=output_dir or None)
    except McpServiceError as e:
        raise click.ClickException(str(e))


def main():
    cli(
        default_map={
            "draw": {"avl_classes": dir()},
            "graphdata": {"avl_classes": dir()},
            "visualise": {"avl_classes": dir()},
        }
    )


if __name__ == "__main__":
    main()
