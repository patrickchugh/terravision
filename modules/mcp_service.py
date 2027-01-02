"""Service layer backing the TerraVision MCP server.

This module adapts TerraVision's CLI pipeline for use inside a long-lived
server process. It deliberately contains no MCP protocol code and does not
import the ``mcp`` package, so it remains importable and testable on a
default install without the optional ``[mcp]`` extra.

Three concerns are handled here that the CLI never has to worry about,
because the CLI runs one command per process and then exits:

1. **stdout isolation.** The pipeline writes progress messages to stdout via
   ``click.echo``. Under the MCP stdio transport stdout carries the JSON-RPC
   stream, so a single stray byte corrupts the session. Every pipeline call
   is run with stdout redirected to stderr.
2. **Exit containment.** Several pipeline paths call ``sys.exit()`` on user
   error (a plan with no resources, an unsupported output format, a Graphviz
   failure). In a server that would terminate the process, so ``SystemExit``
   is caught and converted into :class:`McpServiceError`.
3. **Global state.** ``drawing`` and ``helpers`` hold module-level rendering
   options, and ``resource_classes`` holds a diagram contextvar. The CLI sets
   them once per process; a server must restore them after every call or
   options leak between requests.

Because output paths are resolved relative to the process working directory,
and because the guards above mutate module-level state, all pipeline work is
serialised under a single lock. Concurrency is not useful here anyway --- the
dominant cost is ``terraform plan``, which is itself a subprocess.
"""

import contextlib
import os
import re
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Iterator, List, Optional, Sequence, Set, Tuple

# Node address rule for graphs passed to render_graph. Keep identical to the
# pattern in docs/schemas/terravision-graph-1.0.schema.json and the skill's
# scripts/validate_graph.py; tests/test_mcp_service.py compares all three.
_NODE_ADDRESS = re.compile(
    r"^(module\.[A-Za-z0-9_-]+(\[[^\]]+\])?\.)*[a-z][a-z0-9_]*\.[A-Za-z0-9_-]+(\[[^\]]+\])*(~[0-9]+)?$"
)

# Serialises all pipeline execution. See module docstring.
_PIPELINE_LOCK = threading.Lock()

# Directory that generated files are written to. Configured once at server
# startup by the ``terravision mcp`` command; defaults to the process CWD.
_OUTPUT_DIR: Optional[Path] = None

# Formats every diagram call writes, whatever format was asked for: a PNG to
# look at, an SVG to embed and a draw.io file to edit.
_DIAGRAM_SET = ("png", "svg", "drawio")

# Files rendered by this server process. The diagram view's helper tools only
# read or open paths in this set, so neither an agent nor a view can reach any
# other file on the machine.
_RENDERED: Set[Path] = set()

# Heading drawing.render_diagram uses when no title is set.
_DEFAULT_TITLE = "Cloud Architecture Diagram"

# Formats accepted by ``generate_diagram``. Read from Canvas so this stays in
# sync with the renderer instead of duplicating the list. ``drawio`` is
# handled outside Graphviz and so is not part of that tuple.
_EXTRA_FORMATS = ("drawio",)


class McpServiceError(Exception):
    """A pipeline failure that should be reported to the calling agent.

    Raised in place of ``SystemExit`` and ``TerravisionError`` so that a bad
    request fails one tool call rather than the whole server.
    """


def set_output_dir(path: Optional[str]) -> Path:
    """Set the directory generated files are written to.

    Args:
        path: Target directory, or None to use the current working directory.

    Returns:
        The resolved output directory.

    Raises:
        McpServiceError: If the path exists but is not a directory.
    """
    global _OUTPUT_DIR
    resolved = Path(path).expanduser().resolve() if path else Path.cwd().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise McpServiceError(f"Output path is not a directory: {resolved}")
    resolved.mkdir(parents=True, exist_ok=True)
    _OUTPUT_DIR = resolved
    return resolved


def get_output_dir() -> Path:
    """Return the configured output directory, defaulting to the CWD."""
    return _OUTPUT_DIR if _OUTPUT_DIR is not None else Path.cwd().resolve()


def supported_formats() -> Tuple[str, ...]:
    """Return the output formats ``generate_diagram`` accepts.

    Sourced from ``Canvas`` so the list cannot drift from what the renderer
    actually supports, plus the specially-handled ``drawio``.
    """
    from resource_classes import Canvas

    graphviz_formats = getattr(Canvas, "_Canvas__outformats", ())
    return tuple(sorted(set(graphviz_formats) | set(_EXTRA_FORMATS)))


# Extensions an agent may add to a name; the server adds its own.
_OUTFILE_SUFFIXES = (
    ".tvg.json",
    ".dot.png",
    ".dot.svg",
    ".annotations.yml",
    ".drawio",
    ".html",
    ".json",
    ".png",
    ".svg",
    ".pdf",
    ".dot",
)


def _validate_outfile(outfile: str) -> str:
    """Return the file name to write, from a name or a path.

    Generated files always land in the configured output directory. Coding
    agents think in paths, and rejecting one cost a whole retry, so a path
    is reduced to its last part instead: only the name is ever used, which
    keeps writes inside the output directory. A diagram extension is
    dropped too, since the server adds its own ("architecture.png" would
    otherwise become "architecture.png.dot.png").

    Args:
        outfile: Requested output name or path, without extension.

    Returns:
        The file name, without directories or extension.

    Raises:
        McpServiceError: If no usable name is left.
    """
    # Both separators on every platform, rather than os.path.sep/altsep, so
    # "sub\\name" is treated the same on POSIX as on Windows. A colon is one
    # too: on Windows "D:name" is a path on another drive, not a file name.
    name = re.split(r"[\\/:]", (outfile or "").strip())[-1].strip()
    for suffix in _OUTFILE_SUFFIXES:
        if name.lower().endswith(suffix) and len(name) > len(suffix):
            name = name[: -len(suffix)]
            break
    if not name or name.startswith("."):
        raise McpServiceError(
            f"outfile must name a file, such as 'architecture': {outfile!r}"
        )
    return name


def _refuse_links(outdir: Path, name: str) -> None:
    """Stop before writing if a file this call would write is a link.

    The writers open their files by name, which follows a link and overwrites
    whatever it points to. The output folder can be a checkout of someone
    else's repository, so a link there is not the user's choice. Checked by
    name rather than per format, as one call writes several files.

    Raises:
        McpServiceError: If ``<name>.*`` or ``<name>-<provider>.*`` is a link.
    """
    from modules.provider_detector import PROVIDER_PREFIXES

    stems = (
        name,
        *(f"{name}-{provider}" for provider in set(PROVIDER_PREFIXES.values())),
    )
    starts = tuple(f"{stem}.".casefold() for stem in stems)
    for entry in outdir.iterdir() if outdir.is_dir() else ():
        if entry.name.casefold().startswith(starts) and entry.is_symlink():
            raise McpServiceError(
                f"{entry} is a link, and writing the diagram would overwrite "
                "the file it points to. Remove the link or use another outfile."
            )


def _record_rendered(path: Path, outdir: Path) -> None:
    """Remember a file this server wrote, if it really is in the output folder."""
    resolved = path.resolve()
    if resolved.parent == outdir.resolve():
        _RENDERED.add(resolved)


@contextlib.contextmanager
def _restored_globals() -> Iterator[None]:
    """Save and restore pipeline module-level state around a call.

    Covers ``drawing.DIAGRAM_FONTSIZE`` / ``DIAGRAM_ICONSIZE``,
    ``helpers.USE_TF_NAMES`` / ``USE_RESOURCE_NAMES`` /
    ``_RESOURCE_ORIGINAL_META``, and the ``resource_classes`` diagram
    contextvar. Without this, options set by one request leak into the next.
    """
    import modules.drawing as drawing
    import modules.helpers as helpers
    from resource_classes import setdiagram

    saved = (
        drawing.DIAGRAM_FONTSIZE,
        drawing.DIAGRAM_ICONSIZE,
        helpers.USE_TF_NAMES,
        helpers.USE_RESOURCE_NAMES,
        helpers._RESOURCE_ORIGINAL_META,
    )
    try:
        yield
    finally:
        (
            drawing.DIAGRAM_FONTSIZE,
            drawing.DIAGRAM_ICONSIZE,
            helpers.USE_TF_NAMES,
            helpers.USE_RESOURCE_NAMES,
            helpers._RESOURCE_ORIGINAL_META,
        ) = saved
        setdiagram(None)


@contextlib.contextmanager
def _in_output_dir() -> Iterator[Path]:
    """Run with the process CWD set to the configured output directory.

    The renderers resolve their output paths against ``Path.cwd()``, so this
    is how generated files are placed. Safe only because ``_guarded`` holds
    the pipeline lock for the duration.
    """
    target = get_output_dir()
    target.mkdir(parents=True, exist_ok=True)
    previous = Path.cwd()
    os.chdir(target)
    try:
        yield target
    finally:
        os.chdir(previous)


class _Tee:
    """Write to a real stream while keeping the last lines for diagnostics.

    Pipeline failures report themselves by printing and then calling
    ``exit()``. Under MCP that explanation goes to the server log and is
    invisible to the agent, which is left with a generic abort and no way to
    act on it short of re-running Terraform by hand. Retaining a bounded tail
    lets the actual cause travel back in the tool error.
    """

    def __init__(self, stream: Any, keep: int = 400) -> None:
        self._stream = stream
        self._lines: Deque[str] = deque(maxlen=keep)
        self._partial = ""

    def write(self, text: str) -> int:
        self._stream.write(text)
        self._partial += text
        while "\n" in self._partial:
            line, self._partial = self._partial.split("\n", 1)
            self._lines.append(line)
        return len(text)

    def flush(self) -> None:
        self._stream.flush()

    def tail(self, count: int = 12) -> str:
        """Return the last meaningful lines, ANSI colour codes removed."""
        import re

        lines = list(self._lines)
        if self._partial.strip():
            lines.append(self._partial)
        cleaned = [re.sub(r"\x1b\[[0-9;]*m", "", ln).rstrip() for ln in lines]
        return "\n".join([ln for ln in cleaned if ln.strip()][-count:])


@contextlib.contextmanager
def _guarded(change_dir: bool = True) -> Iterator[Optional[Path]]:
    """Run a pipeline call with all server-safety guards applied.

    Serialises execution, redirects stdout to stderr, optionally moves into
    the output directory, restores global state, and converts pipeline exits
    and errors into :class:`McpServiceError`.

    Args:
        change_dir: Whether to run inside the output directory. False for
            read-only calls that produce no files.

    Yields:
        The output directory when ``change_dir`` is set, otherwise None.

    Raises:
        McpServiceError: For any pipeline failure, including ``SystemExit``.
    """
    from modules.helpers import TerravisionError

    with _PIPELINE_LOCK:
        with contextlib.ExitStack() as stack:
            tee = _Tee(sys.stderr)
            stack.enter_context(contextlib.redirect_stdout(tee))
            stack.enter_context(_restored_globals())
            outdir = stack.enter_context(_in_output_dir()) if change_dir else None
            try:
                yield outdir
            except McpServiceError:
                raise
            except TerravisionError as e:
                raise McpServiceError(str(e)) from e
            except SystemExit as e:
                # The pipeline explains itself by printing and then calling
                # exit(). Replaying the tail is what turns "aborted" into
                # something the caller can act on -- a missing AWS credential
                # or an unparseable module, rather than a bare exit code.
                detail = tee.tail()
                raise McpServiceError(
                    "TerraVision could not process this source "
                    f"(exit code {e.code}).\n"
                    + (
                        f"Last output before it stopped:\n{detail}"
                        if detail
                        else "No further detail was produced."
                    )
                ) from e
            except Exception as e:
                raise McpServiceError(f"{type(e).__name__}: {e}") from e


def _missing_binaries(needs_terraform: bool = True) -> List[str]:
    """Return the required external executables that are not on PATH.

    Reuses the CLI's own dependency table so the two cannot disagree. A graph
    JSON source never runs Terraform, so it is not required in that case.
    """
    import shutil

    from modules.helpers import DEPENDENCIES, get_tf_binary

    missing = []
    for key, info in DEPENDENCIES.items():
        if key == "terraform" and not needs_terraform:
            continue
        for exe in info["executables"] or [get_tf_binary()]:
            if not shutil.which(exe):
                missing.append(exe)
    return missing


def _check_binaries(needs_terraform: bool = True) -> None:
    """Fail with an actionable message when an external dependency is absent.

    ``helpers.check_dependencies()`` calls ``exit(1)`` in this situation, which
    :func:`_guarded` can only report as a generic abort --- and it would blame
    the Terraform plan for what is really a PATH problem. Checking first lets
    the agent be told what is actually wrong.

    A missing binary is disproportionately likely here: MCP servers are spawned
    as child processes and inherit the client's environment, so a client
    launched before PATH was last changed passes a stale copy down.

    Raises:
        McpServiceError: If any required executable is missing.
    """
    from modules.helpers import (
        DEPENDENCIES,
        _get_os_family,
        restore_tool_paths,
        get_tf_binary,
        neato_engine_error,
    )

    restore_tool_paths()
    missing = _missing_binaries(needs_terraform)
    if not missing:
        engine_error = neato_engine_error()
        if engine_error:
            raise McpServiceError(
                f"TerraVision cannot run: Graphviz cannot run its neato layout "
                f"engine ({engine_error}). On Ubuntu 26.04+ and Debian testing it "
                "is a separate package: sudo apt install libgvplugin-neato-layout8"
            )
        return
    # The same per-OS install commands the CLI prints, so a chat app can show
    # the user exactly what to run.
    os_family = _get_os_family()
    commands = [
        line
        for info in DEPENDENCIES.values()
        if set(info["executables"] or [get_tf_binary()]) & set(missing)
        for line in info["install"].get(os_family, info["install"]["default"])
    ]
    needed = (
        "Graphviz and Git"
        if not needs_terraform
        else ("Graphviz, Git and Terraform (or OpenTofu)")
    )
    raise McpServiceError(
        "TerraVision cannot run: "
        + ", ".join(sorted(set(missing)))
        + f" not found on PATH. TerraVision needs {needed}.\n"
        "If these are installed, the MCP server has inherited a stale "
        "environment from the client that launched it --- restart that "
        "client so it picks up the current PATH.\n"
        + ("To install:\n  " + "\n  ".join(commands) + "\n" if commands else "")
        + "Installation: https://patrickchugh.github.io/terravision/installation/"
    )


def _compile(
    source: str,
    varfile: Optional[Sequence[str]],
    workspace: str,
    annotate: str,
    planfile: str,
    graphfile: str,
    upgrade: bool,
    simplified: bool,
    mockcreds: bool = False,
) -> Dict[str, Any]:
    """Run preflight plus the full parse/enrich pipeline.

    Reuses the CLI's own entry points so behaviour cannot drift. Must be
    called inside :func:`_guarded`.
    """
    import modules.graphmaker as graphmaker
    from terravision.terravision import compile_tfdata, preflight_check

    from modules.helpers import needs_terraform as _needs_terraform

    needs_terraform = _needs_terraform(source, planfile)
    _check_binaries(needs_terraform)
    intended_cwd = Path.cwd()
    try:
        # AI annotation is not exposed over MCP, so no backend is requested.
        preflight_check(None, needs_terraform=needs_terraform)
        tfdata = compile_tfdata(
            source,
            list(varfile or []),
            workspace,
            False,  # debug: never write replay files from a server
            annotate,
            planfile,
            graphfile,
            upgrade,
            mockcreds=mockcreds,
        )
    finally:
        # For a real Terraform source, tfwrapper.tf_initplan() ends with
        # os.chdir(START_DIR) -- and START_DIR is captured at import time
        # (tfwrapper.py:25), so it points at wherever the server process was
        # launched, not the output directory _in_output_dir() entered. That
        # is correct for the CLI, where output belongs beside the command
        # that produced it, but it silently strands the working directory
        # here and would drop generated files next to the server instead of
        # in --output-dir. A .json replay source never reaches tfwrapper,
        # which is why only real sources are affected.
        if Path.cwd() != intended_cwd:
            os.chdir(intended_cwd)

    if simplified:
        graphmaker.simplify_graphdict(tfdata)
    return tfdata


def _provider_of(tfdata: Dict[str, Any]) -> str:
    """Return the primary cloud provider detected for this source."""
    from modules.provider_detector import get_primary_provider_or_default

    return get_primary_provider_or_default(tfdata)


def _provider_suffixed(outfile: str, tfdata: Dict[str, Any]) -> str:
    """Append the provider suffix exactly as ``draw`` and ``visualise`` do.

    Deliberately mirrors the CLI branch rather than using
    :func:`_provider_of`: the commands suffix *only* when ``provider_detection``
    is present, and read ``primary_provider`` straight out of it. The two
    differ on a replayed ``tfdata.json`` that carries no detection block, where
    the CLI leaves the filename alone but ``get_primary_provider_or_default``
    would still answer ``aws``. Keeping the logic identical is what makes MCP
    output paths match the equivalent command.
    """
    detection = tfdata.get("provider_detection")
    if not detection:
        return outfile
    provider = detection.get("primary_provider", "aws")
    return outfile if outfile.endswith(f"-{provider}") else f"{outfile}-{provider}"


def run_architecture_graph(
    source: str,
    varfile: Optional[Sequence[str]] = None,
    workspace: str = "default",
    annotate: str = "",
    planfile: str = "",
    graphfile: str = "",
    upgrade: bool = False,
    simplified: bool = False,
    mockcreds: bool = False,
    services_only: bool = False,
) -> Dict[str, Any]:
    """Build the architecture graph for a Terraform source.

    Equivalent to ``terravision graphdata``.

    Returns:
        With ``services_only``, ``{"services", "count", "provider"}``.
        Otherwise ``{"graphdict", "node_count", "edge_count", "provider"}``.
    """
    from modules.helpers import unique_services

    with _guarded(change_dir=False):
        tfdata = _compile(
            source,
            varfile,
            workspace,
            annotate,
            planfile,
            graphfile,
            upgrade,
            simplified,
            mockcreds=mockcreds,
        )
        from modules import graphmaker

        # As `terravision graphdata` writes it, public tv_ names included
        graphdict = graphmaker.innermost_listings({"graphdict": {}, **tfdata})
        provider = _provider_of(tfdata)

        if services_only:
            services = unique_services(list(graphdict.keys()))
            return {
                "services": services,
                "count": len(services),
                "provider": provider,
            }

        return {
            "graphdict": graphdict,
            "node_count": len(graphdict),
            "edge_count": sum(len(v) for v in graphdict.values()),
            "provider": provider,
        }


def _output_file(outdir: Path, name: str, fmt: str) -> Path:
    """Return the path render_diagram writes for ``fmt``.

    render_diagram does not return its path, so it is reconstructed from the
    CLI's naming scheme and checked by the caller rather than trusted.
    """
    return outdir / (f"{name}.drawio" if fmt == "drawio" else f"{name}.dot.{fmt}")


def _render_set(
    tfdata: Dict[str, Any], name: str, requested: str, source: str, outdir: Path
) -> Dict[str, Path]:
    """Render the requested format plus the standard set from one compile.

    render_diagram stores drawing state such as Node objects in tfdata, so
    each format is drawn from a fresh copy of the compiled data. That keeps
    the pipeline, and any ``terraform plan``, to a single run.
    """
    import copy

    import modules.drawing as drawing

    files: Dict[str, Path] = {}
    for fmt in dict.fromkeys((requested, *_DIAGRAM_SET)):
        drawing.render_diagram(copy.deepcopy(tfdata), False, name, fmt, source)
        produced = _output_file(outdir, name, fmt)
        if not produced.exists():
            raise McpServiceError(
                f"Diagram generation reported success but {produced.name} was "
                "not found. See the server log on stderr."
            )
        _record_rendered(produced, outdir)
        files[fmt] = produced
    return files


def _write_graph(tfdata: Dict[str, Any], outdir: Path, name: str, source: str) -> Path:
    """Save the compiled graph as ``<name>.tvg.json`` beside the diagram.

    Gives every diagram, including one drawn from Terraform, a graph file the
    user can edit and render again. A graph file that is itself the source is
    left untouched.
    """
    import json

    import modules.graphmaker as graphmaker

    target = outdir / f"{name}.tvg.json"
    src = Path(source)
    if not (src.is_file() and src.resolve() == target.resolve()):
        # Each node in its innermost container only, as the Graph Format says
        graph = graphmaker.innermost_listings(tfdata) if tfdata.get("graphdict") else {}
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(graph, fh, indent=2, sort_keys=True)
    _record_rendered(target, outdir)
    return target


def _check_flows(flows: Any) -> None:
    """Raise McpServiceError for malformed flows, before anything is written."""
    import modules.annotations as annotations
    from modules.helpers import TerravisionError

    try:
        annotations.check_flows(flows)
    except TerravisionError as e:
        raise McpServiceError(str(e)) from e


# What to offer after presenting a diagram, put in the result itself: the
# model reads tool results far more reliably than its instructions at the
# moment it writes the reply. A diagram drawn from a description is offered
# Terraform; one drawn from Terraform already has its code, and is offered
# only the flow.
_TERRAFORM_OFFER = (
    "For Terraform, write code that creates the resources, zones and "
    "connections in the diagram; do not promise to check it with TerraVision, "
    "since drawing Terraform runs terraform plan, which needs cloud credentials. "
    "After writing it, end that reply with one line offering to add a CI "
    "workflow that redraws the diagram whenever the Terraform changes: "
    "patrickchugh/terravision-action for GitHub Actions, and setups for "
    "GitLab, Jenkins, Azure DevOps and others at "
    "https://patrickchugh.github.io/terravision/cicd-integration/ ."
)

# Carries the design's annotations over to the Terraform, so diagrams drawn
# from it later (by hand, or in CI) keep the title, flows and labels. They
# must be translated: design names such as aws_ecs_fargate.api or
# tv_aws_users.users do not exist in Terraform.
_CARRY_ANNOTATIONS = (
    "Because this diagram has flows or edge labels, also write terravision.yml "
    "in the Terraform folder from the diagram's .annotations.yml file: keep the "
    "title, rename every node in the flows and connect sections to the "
    "Terraform address that creates it (aws_ecs_fargate.api becomes "
    "aws_ecs_service.api, numbered copies such as aws_alb.web~1 become the one "
    "resource), and add the external actors (users, internet) under add:, "
    "since Terraform has none. For a hybrid design, TerraVision draws each "
    "aws_customer_gateway in tv_aws_onprem.corporate_datacenter, so declare "
    "that box and the on-premises systems (tv_aws_server, tv_aws_client) under "
    "add: and list the systems in it under connect:, instead of a second data "
    "centre box. TerraVision loads that file whenever it draws the Terraform, "
    "including in CI."
)


# Offered after a diagram drawn from Terraform: the plan has just worked, so
# the interactive page, which needs one, can be made from the same source.
_EXTRAS_OFFER = (
    "it can also show each resource's deployed values if the user has a "
    "Terraform state file (pass its path as statefile, for example the output "
    "of `terraform show -json` saved to a file; never open or paste the state "
    "yourself, as it can hold secrets, which TerraVision redacts on the page), "
    "and mark security findings on the diagram if Checkov or Trivy is "
    "installed (security 'auto')"
)

_INTERACTIVE_OFFER = (
    "an interactive version to open in a browser, where every resource can be "
    "clicked to see its settings and searched; " + _EXTRAS_OFFER + " (on a "
    "yes, call generate_interactive_html with the same source and the options "
    "the user chose, which runs terraform plan again and takes about as long "
    "as this diagram did, then open the page with open_diagram_file)"
)


def _next_step(
    has_flows: bool, has_labels: bool, offer_terraform: bool
) -> Optional[str]:
    """What the model should offer after presenting a diagram, if anything.

    ``offer_terraform`` is true for a diagram drawn from a graph (a design,
    which can become Terraform); false for one drawn from Terraform, which
    can become the interactive page instead.
    """
    present = "Present the diagram, explaining how requests or data move through it. "
    carry = f" {_CARRY_ANNOTATIONS}" if has_flows or has_labels else ""
    if has_flows:
        if not offer_terraform:
            return (
                f"{present}Then end your reply with one line offering "
                f"{_INTERACTIVE_OFFER}. Do not make it before the user says yes."
            )
        return (
            f"{present}Then end your reply with one line offering to write "
            f"Terraform for this architecture. {_TERRAFORM_OFFER}{carry} Do not "
            "write it before the user says yes."
        )
    flow = "adding that flow to the diagram as numbered steps with a legend"
    if not has_labels:
        flow += " and short labels on the connections"
    again = "flows" if has_labels else "flows and edge_labels"
    if offer_terraform:
        return (
            f"{present}Then end your reply with one line offering two next steps: "
            f"{flow}, or writing Terraform for this architecture. On a yes to the "
            f"flow, render the same graph again with {again}. {_TERRAFORM_OFFER}"
            f"{carry} Do neither before the user says yes."
        )
    return (
        f"{present}Then end your reply with one line offering two next steps: "
        f"{flow}, or {_INTERACTIVE_OFFER}. On a yes to the flow, draw it again "
        f"with {again}. Do neither before the user says yes."
    )


def _check_edge_labels(edge_labels: Any) -> Dict[str, List[Dict[str, str]]]:
    """Convert edge_labels to the connect format, or raise McpServiceError."""
    import modules.annotations as annotations
    from modules.helpers import TerravisionError

    try:
        return annotations.edge_labels_to_connect(edge_labels)
    except TerravisionError as e:
        raise McpServiceError(str(e)) from e


def _check_attributes(attributes: Any) -> Dict[str, Dict[str, Any]]:
    """Check attributes have the annotation ``update`` shape, or raise."""
    import modules.annotations as annotations
    from modules.helpers import TerravisionError

    try:
        return annotations.check_attribute_updates(attributes, "attributes")
    except TerravisionError as e:
        raise McpServiceError(str(e)) from e


def _check_additions(
    flows: Any, edge_labels: Any, attributes: Any
) -> Optional[Dict[str, List[Dict[str, str]]]]:
    """Check what the agent adds to a graph; edge labels in connect format."""
    if flows:
        _check_flows(flows)
    connect = _check_edge_labels(edge_labels) if edge_labels else None
    if attributes:
        _check_attributes(attributes)
    return connect


def _apply_flows(tfdata: Dict[str, Any], flows: Dict[str, Any]) -> List[str]:
    """Add the agent's flows, and return warnings about steps not drawn."""
    import modules.annotations as annotations

    # The agent's flows replace any of the same name from a file.
    merged = {**(tfdata.get("annotations") or {}).get("flows", {}), **flows}
    tfdata.setdefault("annotations", {})["flows"] = merged
    return annotations.flow_warnings(flows, tfdata.get("graphdict", {}))


def _apply_edge_labels(
    tfdata: Dict[str, Any], connect: Dict[str, List[Dict[str, str]]]
) -> List[str]:
    """Add the agent's edge labels, and return warnings about ones not drawn."""
    import modules.annotations as annotations

    # The agent's labels win; they are also kept in the annotations
    # so the saved file draws them again.
    found = annotations.apply_edge_labels(tfdata, connect)
    saved = tfdata.setdefault("annotations", {}).setdefault("connect", {})
    for src, entries in connect.items():
        ours = {dst for entry in entries for dst in entry}
        kept = [
            e for e in saved.get(src, []) if not (isinstance(e, dict) and set(e) & ours)
        ]
        saved[src] = entries + kept
    return found


def _apply_attributes(
    tfdata: Dict[str, Any], attributes: Dict[str, Dict[str, Any]]
) -> List[str]:
    """Set the agent's attributes, and return warnings about unknown nodes."""
    import modules.annotations as annotations

    # The agent's attributes win, attribute by attribute, and are
    # kept in the annotations so the saved file sets them again.
    found = annotations.apply_attribute_updates(tfdata, attributes)
    saved = tfdata.setdefault("annotations", {}).setdefault("update", {})
    for node, attrs in attributes.items():
        saved[node] = {**(saved.get(node) or {}), **attrs}
    return found


def _with_overview_offer(step: Optional[str], tfdata: Dict[str, Any]) -> Optional[str]:
    """Add an offer of the overview to a big diagram's next step.

    A big diagram is hard to read (issue #314).
    """
    import modules.helpers as helpers

    count = helpers.drawn_resource_count(tfdata)
    if count <= helpers.SIMPLIFY_TIP_OVER:
        return step
    return (
        f"{step or ''} The diagram draws {count} resources, too many to "
        "read at a glance: also offer to draw it again with "
        "simplified=true, an overview without networking and IAM detail."
    ).strip()


def _write_annotations(tfdata: Dict[str, Any], outdir: Path, name: str) -> Path:
    """Save the title, flows, edge labels and attributes as ``<name>.annotations.yml``.

    ``terravision draw --source <name>.tvg.json --annotate <this file>``
    then draws the same diagram, badges and legend included.
    """
    import yaml

    import modules.helpers as helpers
    from modules.annotations import GRAPH_ANNOTATION_KEYS

    kept = {
        k: v
        for k, v in (tfdata.get("annotations") or {}).items()
        if k in GRAPH_ANNOTATION_KEYS and k != "format"
    }
    target = outdir / f"{name}.annotations.yml"
    with open(target, "w", encoding="utf-8") as fh:
        yaml.safe_dump(
            helpers.rename_nodes({"format": "0.3", **kept}, helpers.public_name),
            fh,
            sort_keys=False,
            allow_unicode=True,
        )
    _record_rendered(target, outdir)
    return target


def _preview_png(
    path: Path, max_edge: int = 1568, max_bytes: int = 1_000_000
) -> Optional[bytes]:
    """Return a PNG small enough to send inline to a chat app, or None.

    Rendered diagrams are several thousand pixels on each side. 1568 pixels
    on the long edge is the largest size Claude models use without scaling
    down, and a typical diagram stays under 300 KB at that size. Very large
    diagrams fall back to a 256-colour palette, then to smaller sizes. The
    preview is best effort: without Pillow, or on any error, the call still
    succeeds and simply carries no image.
    """
    try:
        import io

        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(path) as img:
            img.load()
            edge, palette = max_edge, False
            while True:
                small = img.copy()
                small.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                if palette:
                    small = small.convert("RGBA").quantize(
                        256, method=Image.Quantize.FASTOCTREE
                    )
                buf = io.BytesIO()
                small.save(buf, "PNG", optimize=True)
                data = buf.getvalue()
                if len(data) <= max_bytes or edge <= 512:
                    return data
                if palette:
                    edge = int(edge * 0.75)
                palette = True
    except Exception as e:  # noqa: BLE001 - a preview must never fail a render
        print(f"TerraVision: no preview for {path.name}: {e}", file=sys.stderr)
        return None


def run_diagram(
    source: str,
    varfile: Optional[Sequence[str]] = None,
    workspace: str = "default",
    annotate: str = "",
    planfile: str = "",
    graphfile: str = "",
    upgrade: bool = False,
    simplified: bool = False,
    mockcreds: bool = False,
    format: str = "png",
    outfile: str = "architecture",
    use_tf_names: bool = False,
    use_resource_names: bool = False,
    fontsize: Optional[int] = None,
    iconsize: Optional[int] = None,
    title: Optional[str] = None,
    preview: bool = True,
    flows: Optional[Dict[str, Any]] = None,
    edge_labels: Optional[Dict[str, str]] = None,
    attributes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Render an architecture diagram to files.

    Equivalent to ``terravision draw``, but always writes the full set: the
    requested format plus a PNG, an SVG, a draw.io file and the graph as
    ``.tvg.json``, so the result can be viewed, embedded and edited straight
    away. Returns paths rather than contents.

    Returns:
        ``{"path", "format", "provider", "title", "files"}``, where ``path``
        is the file in the requested format and ``files`` maps ``png``,
        ``svg``, ``drawio``, ``graph`` (and the requested format) to paths.
        With ``preview``, ``_preview_png`` holds a small PNG as bytes, or
        None; the MCP layer sends it inline and removes the key. With
        ``flows``, ``edge_labels`` or ``attributes``, ``files`` also has
        ``annotations``, and ``warnings`` lists steps and labels that are
        not drawn and attributes for nodes the graph does not have.
        ``attributes`` applies as an annotation ``update`` section does.
    """
    import modules.drawing as drawing
    import modules.helpers as helpers

    fmt = (format or "png").strip().lower()
    allowed = supported_formats()
    if fmt not in allowed:
        raise McpServiceError(
            f"Unsupported format {format!r}. Supported: {', '.join(allowed)}"
        )
    name = _validate_outfile(outfile)
    # tv_ names for invented types are the pipeline's short names (#255)
    flows, edge_labels, attributes = (
        helpers.rename_nodes(x, helpers.internal_name) if x else x
        for x in (flows, edge_labels, attributes)
    )
    connect = _check_additions(flows, edge_labels, attributes)

    with _guarded() as outdir:
        _refuse_links(outdir, name)
        tfdata = _compile(
            source,
            varfile,
            workspace,
            annotate,
            planfile,
            graphfile,
            upgrade,
            simplified,
            mockcreds=mockcreds,
        )
        provider = _provider_of(tfdata)

        helpers.USE_TF_NAMES = use_tf_names
        helpers.USE_RESOURCE_NAMES = use_resource_names
        helpers._RESOURCE_ORIGINAL_META = tfdata.get("original_metadata")
        drawing.DIAGRAM_FONTSIZE = fontsize
        drawing.DIAGRAM_ICONSIZE = iconsize
        if title:
            tfdata.setdefault("annotations", {})["title"] = title
        found: List[str] = []
        if flows:
            found += _apply_flows(tfdata, flows)
        if connect:
            found += _apply_edge_labels(tfdata, connect)
        if attributes:
            found += _apply_attributes(tfdata, attributes)

        final_name = _provider_suffixed(name, tfdata)
        files = _render_set(tfdata, final_name, fmt, source, outdir)
        graph = _write_graph(tfdata, outdir, final_name, source)

        result: Dict[str, Any] = {
            "path": str(files[fmt]),
            "format": fmt,
            "provider": provider,
            "title": tfdata.get("annotations", {}).get("title") or _DEFAULT_TITLE,
            "files": {**{k: str(v) for k, v in files.items()}, "graph": str(graph)},
        }
        if flows or connect or attributes:
            result["files"]["annotations"] = str(
                _write_annotations(tfdata, outdir, final_name)
            )
        if found:
            result["warnings"] = found
        step = _next_step(
            bool(flows), bool(connect), helpers.is_graph_file_source(source)
        )
        if not simplified:
            step = _with_overview_offer(step, tfdata)
        if step:
            result["next_step"] = step
        if preview:
            result["_preview_png"] = _preview_png(files["png"])
        return result


def run_interactive_html(
    source: str,
    varfile: Optional[Sequence[str]] = None,
    workspace: str = "default",
    annotate: str = "",
    planfile: str = "",
    graphfile: str = "",
    upgrade: bool = False,
    simplified: bool = False,
    mockcreds: bool = False,
    outfile: str = "architecture",
    use_tf_names: bool = False,
    use_resource_names: bool = False,
    fontsize: Optional[int] = None,
    iconsize: Optional[int] = None,
    title: Optional[str] = None,
    statefile: str = "",
    security: str = "",
) -> Dict[str, Any]:
    """Render a self-contained interactive HTML diagram.

    Equivalent to ``terravision visualise``. The output embeds the diagram,
    resource metadata and its own JavaScript, so it opens offline.

    Returns:
        ``{"path", "provider"}``, and with ``security`` or ``statefile`` what
        they found: ``findings``, ``differences`` and ``findings_path``, a file
        with all of it.
    """
    import modules.drawing as drawing
    import modules.helpers as helpers
    import modules.html_renderer as html_renderer
    import modules.review_findings as review_findings

    if helpers.is_graph_file_source(source):
        raise McpServiceError(helpers.VISUALISE_GRAPH_FILE_ERROR)
    name = _validate_outfile(outfile)

    with _guarded() as outdir:
        _refuse_links(outdir, name)
        tfdata = _compile(
            source,
            varfile,
            workspace,
            annotate,
            planfile,
            graphfile,
            upgrade,
            simplified,
            mockcreds=mockcreds,
        )
        provider = _provider_of(tfdata)

        helpers.USE_TF_NAMES = use_tf_names
        helpers.USE_RESOURCE_NAMES = use_resource_names
        helpers._RESOURCE_ORIGINAL_META = tfdata.get("original_metadata")
        drawing.DIAGRAM_FONTSIZE = fontsize
        drawing.DIAGRAM_ICONSIZE = iconsize
        if title:
            tfdata.setdefault("annotations", {})["title"] = title

        messages: List[str] = []
        if statefile:
            import modules.state_reader as state_reader

            try:
                messages = state_reader.attach_state(tfdata, statefile)
            except state_reader.StateError as e:
                raise McpServiceError(str(e)) from e
        if security:
            import modules.security_scan as security_scan

            try:
                messages += security_scan.attach_findings(tfdata, security)
            except security_scan.ScanError as e:
                raise McpServiceError(str(e)) from e

        final_name = _provider_suffixed(name, tfdata)
        review = html_renderer.render_html(tfdata, False, final_name, source)

        produced = outdir / f"{final_name}.html"
        if not produced.exists():
            raise McpServiceError(
                f"HTML generation reported success but {produced.name} was "
                "not found. See the server log on stderr."
            )

        _record_rendered(produced, outdir)
        result: Dict[str, Any] = {"path": str(produced), "provider": provider}
        if messages:
            result["messages"] = messages
        if review:
            findings_path = outdir / html_renderer.findings_file(final_name).name
            _record_rendered(findings_path, outdir)
            result["findings_path"] = str(findings_path)
            result.update(review_findings.for_assistant(review))
        step = _interactive_next_step(
            bool(statefile), bool(security), _has_results(review)
        )
        if step:
            result["next_step"] = step
        return result


def _has_results(review: Optional[Dict[str, Any]]) -> bool:
    """Whether a review found anything for a team to act on."""
    return bool(review) and bool(
        review.get("findings") or any((review.get("differences") or {}).values())
    )


def _interactive_next_step(
    has_state: bool, has_security: bool, has_results: bool = False
) -> Optional[str]:
    """What to offer after an interactive page: an action list for what it
    found, and the options not yet used."""
    offers = []
    if has_results:
        offers.append(
            "write the team that owns the code a list of actions from the "
            "findings and differences, most urgent first (findings_path has all "
            "of them when this result is cut short)"
        )
    if not has_state:
        offers.append(
            "make the page again with deployed values from a Terraform state file, if the user has one "
            "(statefile: its path, for example `terraform show -json` saved to a "
            "file; never open or paste the state yourself, as it can hold "
            "secrets, which TerraVision redacts on the page)"
        )
    if not has_security:
        offers.append(
            "make the page again with security findings marked on the diagram, if Checkov or Trivy is "
            "installed (security 'auto')"
        )
    if not offers:
        return None
    return (
        "Open the page with open_diagram_file. Then end your reply with one line "
        "offering to " + ", or to ".join(offers) + ". Do not "
        "before the user says yes."
    )


def _check_graph(graph: Any) -> None:
    """Raise McpServiceError unless a graph maps addresses to address lists."""
    if not isinstance(graph, dict) or not graph:
        raise McpServiceError(
            "graph must be a non-empty JSON object mapping node addresses to "
            "lists of connected node addresses."
        )
    for node, targets in graph.items():
        if not isinstance(node, str) or not _NODE_ADDRESS.match(node):
            raise McpServiceError(
                f"Invalid node address {node!r}: expected '<type>.<name>', "
                "e.g. 'aws_s3_bucket.assets'."
            )
        if not isinstance(targets, list) or not all(
            isinstance(t, str) for t in targets
        ):
            raise McpServiceError(
                f"Connections for {node!r} must be a list of node address strings."
            )
        for t in targets:
            if not _NODE_ADDRESS.match(t):
                raise McpServiceError(
                    f"Invalid connection {t!r} from {node!r}: expected "
                    "'<type>.<name>', e.g. 'aws_s3_bucket.assets'."
                )


def run_render_graph(
    graph: Dict[str, List[str]],
    format: str = "png",
    outfile: str = "architecture",
    fontsize: Optional[int] = None,
    iconsize: Optional[int] = None,
    title: Optional[str] = None,
    preview: bool = True,
    flows: Optional[Dict[str, Any]] = None,
    edge_labels: Optional[Dict[str, str]] = None,
    attributes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Render a diagram from an inline TerraVision graph dictionary.

    This is the renderer-only path: no Terraform, no cloud credentials, no
    files to stage. ``graph`` maps each node address (``<provider_type>.<name>``,
    e.g. ``aws_lambda_function.orders``) to the list of node addresses it
    connects to or contains. See the Graph Format reference for the rules.

    The graph is written to ``<outfile>.tvg.json`` in the output directory
    and then rendered exactly as ``terravision draw --source <that file>``
    would, so the CLI and MCP paths cannot drift.

    Returns:
        :func:`run_diagram`'s result plus ``graph_path``, ``node_count`` and
        ``edge_count``, and ``warnings`` when parts of the graph will not
        draw the way they read (see :func:`graph_warnings`), flow steps
        and edge labels are not drawn, or attributes name nodes the graph
        does not have.
    """
    import json

    _check_graph(graph)
    found = graph_warnings(graph)

    # Refuse a graph that mixes providers before writing anything, so a
    # rejected call leaves no file behind.
    from modules.helpers import TerravisionError
    from modules.tfwrapper import _check_single_provider

    import modules.helpers as helpers

    # tv_ names for invented types are the pipeline's short names (#255)
    graph, flows, edge_labels, attributes = (
        helpers.rename_nodes(x, helpers.internal_name) if x else x
        for x in (graph, flows, edge_labels, attributes)
    )
    try:
        _check_single_provider(graph)
    except TerravisionError as e:
        raise McpServiceError(str(e)) from e
    _check_additions(flows, edge_labels, attributes)

    # Any target that has no entry of its own is a leaf; add it so the caller
    # does not have to list every node twice. Copy first so the caller's dict
    # is left untouched.
    graph = {node: list(targets) for node, targets in graph.items()}
    for targets in list(graph.values()):
        for t in targets:
            graph.setdefault(t, [])

    name = _validate_outfile(outfile)
    outdir = get_output_dir()
    outdir.mkdir(parents=True, exist_ok=True)
    _refuse_links(outdir, name)
    graph_path = outdir / f"{name}.tvg.json"
    with open(graph_path, "w", encoding="utf-8") as fh:
        json.dump(graph, fh, indent=2)

    result = run_diagram(
        source=str(graph_path),
        format=format,
        outfile=name,
        fontsize=fontsize,
        iconsize=iconsize,
        title=title,
        preview=preview,
        flows=flows,
        edge_labels=edge_labels,
        attributes=attributes,
    )
    result["graph_path"] = str(graph_path)
    found += result.pop("warnings", [])
    if found:
        result["warnings"] = found
    result["node_count"] = len(graph)
    result["edge_count"] = sum(len(v) for v in graph.values())
    return result


# Names a diagram call gives its files. Files named like this directly inside
# the output folder can be opened and read; a package.json or index.html that
# happens to be there cannot.
_OUTPUT_NAME = re.compile(
    r".+(\.tvg\.json|\.annotations\.yml|\.drawio|\.dot\.[a-z0-9]+"
    r"|-(aws|azure|gcp)\.html)",
    re.IGNORECASE,
)


def _rendered_file(path: str) -> Path:
    """Resolve ``path`` and check it is a diagram file this server may open.

    Allowed: a file this process wrote, or a file named the way TerraVision
    names its files that sits directly in the configured output folder. The second
    rule keeps a diagram's buttons working after the server restarts (an
    update, an app restart), when this process never saw the file; before,
    every earlier diagram's buttons failed. Anything else, including a path
    that leads outside the folder through a link, is refused.

    Raises:
        McpServiceError: For any other path.
    """
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        resolved = None
    if resolved is not None and resolved.is_file():
        if resolved in _RENDERED:
            return resolved
        try:
            outdir = get_output_dir().resolve()
        except OSError:
            outdir = None
        if (
            outdir is not None
            and resolved.parent == outdir
            and _OUTPUT_NAME.fullmatch(resolved.name)
        ):
            return resolved
    raise McpServiceError(
        f"{path!r} is not a diagram file in TerraVision's output folder "
        f"({get_output_dir()})."
    )


# Media types for the files a diagram call writes. Text formats are returned
# as text so the view can show and copy them without decoding.
_TEXT_MEDIA_TYPES = {
    ".svg": "image/svg+xml",
    ".drawio": "application/vnd.jgraph.mxfile",
    ".json": "application/json",
    ".dot": "text/vnd.graphviz",
    ".yml": "application/yaml",
}


def read_output_file(path: str) -> Dict[str, Any]:
    """Return the contents of a file this server rendered.

    Used by the diagram view to show the SVG at full resolution and to copy
    the graph JSON. Only files in the rendered set can be read.

    Returns:
        ``{"name", "mimeType", "text"}`` for text formats, otherwise
        ``{"name", "mimeType", "blob"}`` with base64 content.
    """
    import base64
    import mimetypes

    resolved = _rendered_file(path)
    media_type = _TEXT_MEDIA_TYPES.get(resolved.suffix.lower())
    if media_type:
        return {
            "name": resolved.name,
            "mimeType": media_type,
            "text": resolved.read_text(encoding="utf-8"),
        }
    return {
        "name": resolved.name,
        "mimeType": mimetypes.guess_type(resolved.name)[0]
        or "application/octet-stream",
        "blob": base64.b64encode(resolved.read_bytes()).decode("ascii"),
    }


# Where X11 display sockets live on Linux. Only read, to find a display;
# nothing is written there, and only sockets owned by the user or root are
# trusted (see _owned_by_user_or_root).
_X11_SOCKET_DIR = Path("/tmp/.X11-unix")  # noqa: S108  # NOSONAR


def _owned_by_user_or_root(path: Path) -> bool:
    """Return True if path belongs to this user or to root.

    /tmp/.X11-unix is writable by every user, so another local user could
    plant a display socket there and receive the window a diagram opens in.
    A real X server's socket belongs to root, or to the user for Xwayland.
    """
    try:
        return path.stat().st_uid in (os.getuid(), 0)
    except OSError:
        return False


# Session variables xdg-open needs: where to display, how to reach the
# desktop's D-Bus, and which desktop it is, which decides the default apps.
_DESKTOP_VARS = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_TYPE",
    "XDG_DATA_DIRS",
    "DESKTOP_SESSION",
)


def _systemd_session_env(env: Dict[str, str]) -> Dict[str, str]:
    """The desktop session's variables as the systemd user manager holds them.

    GNOME, KDE and other systemd-based desktops register their session
    environment there, so it is available even to a process started with
    almost none. Returns an empty dict when systemd is not in use.
    """
    import subprocess

    try:
        result = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    found = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in _DESKTOP_VARS and not value.startswith("$'"):
            found[key] = value
    return found


def _wayland_display(runtime: Path) -> Optional[str]:
    """The first Wayland display socket in the user's runtime directory."""
    found = sorted(
        p.name for p in runtime.glob("wayland-*") if not p.name.endswith(".lock")
    )
    return found[0] if found else None


def _x11_display() -> Optional[str]:
    """The first X11 display with a socket this user may use."""
    if not _X11_SOCKET_DIR.is_dir():
        return None
    found = sorted(
        p.name[1:]
        for p in _X11_SOCKET_DIR.glob("X*")
        if p.name[1:].isdigit() and _owned_by_user_or_root(p)
    )
    return f":{found[0]}" if found else None


def _has_display(env: Dict[str, str]) -> bool:
    """Whether an environment names an X11 or Wayland display."""
    return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))


def _add_session_variables(env: Dict[str, str], runtime: Path) -> None:
    """Fill in what the user's runtime directory says about the session."""
    env.setdefault("XDG_RUNTIME_DIR", str(runtime))
    for key, value in _systemd_session_env(env).items():
        env.setdefault(key, value)
    bus = runtime / "bus"
    if bus.exists():
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus}")
    wayland = _wayland_display(runtime)
    if wayland and not env.get("WAYLAND_DISPLAY"):
        env["WAYLAND_DISPLAY"] = wayland


def _linux_desktop_env() -> Optional[Dict[str, str]]:
    """Return an environment that can reach the user's desktop, or None.

    Desktop apps such as Claude Desktop start MCP servers with little more
    than HOME and PATH. Without DISPLAY or WAYLAND_DISPLAY xdg-open cannot
    show anything, and without XDG_CURRENT_DESKTOP it ignores the desktop's
    default apps (a PNG opened in a web browser instead of the image
    viewer). The session's own values are read from the systemd user
    manager; failing that, the display and D-Bus sockets are found in their
    standard places: the user's runtime directory (``/run/user/<uid>``) and
    ``/tmp/.X11-unix``. Variables already set are never replaced. Returns
    None when there is no desktop session at all, for example over SSH.
    """
    env = dict(os.environ)
    if _has_display(env) and env.get("XDG_CURRENT_DESKTOP"):
        return env
    runtime = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if runtime.is_dir():
        _add_session_variables(env, runtime)
    if not env.get("DISPLAY"):
        display = _x11_display()
        if display:
            env["DISPLAY"] = display
    return env if _has_display(env) else None


def _open_command(system: str, target: str, reveal: bool) -> List[str]:
    """Command that opens ``target``, or shows it in its folder."""
    import modules.helpers as helpers

    if system == "Windows":
        return ["explorer", f"/select,{target}"]
    if system == "Darwin":
        return ["open", "-R", target] if reveal else ["open", target]
    opener = "wslview" if helpers.is_wsl() else "xdg-open"
    return [opener, str(Path(target).parent) if reveal else target]


def _launch(target: str, reveal: bool = False) -> None:
    """Open ``target``, a file or a URL, in its default app.

    With ``reveal``, shows the file in its folder instead.

    Raises:
        McpServiceError: When there is no desktop to open it on, or the
            opener is missing.
    """
    import platform
    import subprocess

    system = platform.system()
    if system == "Windows" and not reveal:
        # Opening the diagram in its default app is the point of the tool
        os.startfile(target)  # type: ignore[attr-defined]  # noqa: S606
        return
    command = _open_command(system, target, reveal)
    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if system != "Windows":
        popen_kwargs["start_new_session"] = True
    if command[0] == "xdg-open":
        popen_kwargs["env"] = _desktop_env_for(target)
    try:
        subprocess.Popen(command, **popen_kwargs)
    except OSError as e:
        raise McpServiceError(f"Could not open {target}: {e}") from e


def _desktop_env_for(target: str) -> Dict[str, str]:
    """Return the Linux desktop environment, or explain that there is none."""
    desktop = _linux_desktop_env()
    if desktop is None:
        raise McpServiceError(
            f"There is no desktop session here to open files in. "
            f"The file is at {target}"
        )
    return desktop


# The media type the draw.io desktop app registers for .drawio files.
_DRAWIO_MIME = "application/vnd.jgraph.mxfile"
_DRAWIO_WEB = "https://app.diagrams.net/"


def _windows_has_app_for(extension: str) -> bool:
    """Whether Windows has an app set to open files with ``extension``.

    Without one, opening such a file shows the "How do you want to open this
    file?" dialog.
    """
    import ctypes

    try:
        query = ctypes.windll.shlwapi.AssocQueryStringW  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return True
    # ASSOCF_INIT_IGNOREUNKNOWN (0x400) fails instead of naming the "Open
    # with" dialog. Ask for the executable, then the app's name: apps from
    # the Microsoft Store may only have the second.
    for what in (2, 4):  # ASSOCSTR_EXECUTABLE, ASSOCSTR_FRIENDLYAPPNAME
        size = ctypes.c_ulong(0)
        if query(0x400, what, extension, None, None, ctypes.byref(size)) >= 0:
            return True
    return False


def _linux_has_drawio_app(path: Path) -> bool:
    """Whether the Linux desktop has an app set for draw.io files.

    Without the draw.io app installed, a .drawio file is plain XML to the
    desktop, and xdg-open shows it in a text editor.
    """
    import subprocess

    env = _desktop_env_for(str(path))

    def query(*args: str) -> str:
        return subprocess.run(
            ["xdg-mime", "query", *args],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()

    try:
        return query("filetype", str(path)) == _DRAWIO_MIME and bool(
            query("default", _DRAWIO_MIME)
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _open_in_drawio_app(path: Path) -> bool:
    """Open a .drawio file in the app set for it; False when there is none."""
    import platform
    import subprocess

    import modules.helpers as helpers

    system = platform.system()
    if system == "Darwin":
        # open exits non-zero ("No application knows how to open") when no
        # app claims the file, so trying it is the check.
        try:
            done = subprocess.run(
                ["open", str(path)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 0
    if system == "Windows":
        known = _windows_has_app_for(".drawio")
    elif helpers.is_wsl():
        known = True
    else:
        known = _linux_has_drawio_app(path)
    if known:
        _launch(str(path))
    return known


def drawio_web_url(path: Path) -> str:
    """Return a URL that opens the .drawio file at ``path`` in draw.io's web app.

    The diagram travels in the URL's fragment (after ``#``), which the
    browser never sends to a server: draw.io reads it in the page, so the
    diagram stays on the user's computer. The encoding is draw.io's own for
    ``#R`` links: the XML URI-encoded, raw-deflated and base64-encoded.
    """
    import base64
    import urllib.parse
    import zlib

    xml = path.read_text(encoding="utf-8")
    deflate = zlib.compressobj(9, zlib.DEFLATED, -15)
    packed = deflate.compress(urllib.parse.quote(xml, safe="-_.!~*'()").encode("ascii"))
    packed += deflate.flush()
    data = urllib.parse.quote(base64.b64encode(packed).decode("ascii"), safe="")
    title = urllib.parse.quote(path.name, safe="")
    return f"{_DRAWIO_WEB}?title={title}#R{data}"


def _drawio_web_target(path: Path) -> str:
    """Return what to open to show ``path`` in draw.io's web app.

    That is the URL itself, except on Windows: it hands URLs to the browser
    through the shell, which cuts off URLs this long, so the browser gets a
    small local page that forwards to it instead.
    """
    import html
    import json
    import platform
    import tempfile

    url = drawio_web_url(path)
    if platform.system() != "Windows":
        return url
    page = Path(tempfile.gettempdir()) / "terravision-drawio" / f"{path.stem}.html"
    page.parent.mkdir(exist_ok=True)
    page.write_text(
        '<!doctype html><meta charset="utf-8">'
        f"<title>{html.escape(path.name)} - draw.io</title>"
        f"<script>location.replace({json.dumps(url)});</script>"
        f'<p>Opening <a href="{html.escape(url)}">{html.escape(path.name)}'
        "</a> in draw.io...</p>",
        encoding="utf-8",
    )
    return str(page)


def open_output_file(path: str, reveal: bool = False) -> Dict[str, Any]:
    """Open a rendered file in the user's default app, or show it in its folder.

    The server runs on the user's own machine, so this works in every chat
    app, including those whose sandbox blocks downloads. Only files in the
    rendered set can be opened. A .drawio file opens in draw.io's web app
    when no app is set to open it, and the result then has ``browser``.

    Raises:
        McpServiceError: For an unknown path, or when there is no desktop to
            open it on, for example a Linux server without a display.
    """
    resolved = _rendered_file(path)
    target = str(resolved)
    if not reveal and resolved.suffix.lower() == ".drawio":
        if _open_in_drawio_app(resolved):
            return {"opened": target, "reveal": False}
        _launch(_drawio_web_target(resolved))
        return {"opened": target, "reveal": False, "browser": True}
    _launch(target, reveal)
    return {"opened": target, "reveal": reveal}


# The agent skill's folder, installed alongside the package so the MCP server
# can give the same guidance to apps that have the server but not the skill.
_SKILL_DIR = (
    Path(__file__).resolve().parents[1] / "skills" / "terravision-cloud-diagrams"
)

# Worked example graphs for each provider, closest to common requests first.
_EXAMPLES = {
    "aws": ("three-tier-web", "aws-event-driven"),
    "azure": ("azure-three-tier", "azure-web-app"),
    "gcp": ("gcp-three-tier", "gcp-serverless-api"),
}

# Node address prefixes for each provider, including its tv_ pseudo-nodes.
_TYPE_PREFIXES = {
    "aws": ("aws_", "tv_aws_"),
    "azure": ("azurerm_", "tv_azurerm_", "tv_azure_"),
    "gcp": ("google_", "tv_gcp_"),
}


def _gallery_render_args(annotations: Dict[str, Any]) -> Dict[str, Any]:
    """A gallery annotations file as render_graph's title, attributes,
    edge_labels and flows, so an agent can pass them straight through."""
    args: Dict[str, Any] = {"title": annotations.get("title")}
    if annotations.get("update"):
        args["attributes"] = annotations["update"]
    edge_labels = {
        f"{src} -> {dst}": label
        for src, targets in (annotations.get("connect") or {}).items()
        for target in targets
        for dst, label in target.items()
    }
    if edge_labels:
        args["edge_labels"] = edge_labels
    if annotations.get("flows"):
        args["flows"] = annotations["flows"]
    return args


def diagram_guide(
    provider: str, pattern: Optional[str] = None, example: Optional[str] = None
) -> Dict[str, Any]:
    """Return what an agent needs to write a good graph for ``provider``.

    With ``pattern``, returns just that graph from the pattern library, built
    by scripts/gen_example_patterns.py from TerraVision's own output for real
    Terraform, so a diagram of a service mix the main examples do not cover
    keeps TerraVision's level of detail.

    With ``example``, returns one design from the gallery (copied into the
    skill by scripts/sync_skill_gallery.py): its graph, and its title, CIDR
    ranges, arrow labels and numbered flows as render_graph arguments.

    The same material the agent skill gives Claude Code: the graph format
    rules (type picks, containers, what is drawn and what is not), worked
    example graphs and the node types this provider can use. The examples
    carry most of the value: they show availability zones, public and
    private subnets, NAT gateways routed to the internet and shared services
    the way a cloud architect draws them.

    Raises:
        McpServiceError: For an unknown provider, or when the skill files
            are missing from the installation.
    """
    import json

    key = (provider or "").strip().lower()
    if key not in _EXAMPLES:
        raise McpServiceError(
            f"Unknown provider {provider!r}. Use one of: aws, azure, gcp."
        )
    patterns_dir = _SKILL_DIR / "examples" / "patterns"
    try:
        catalogue = [
            entry
            for entry in json.loads((patterns_dir / "index.json").read_text())
            if entry["provider"] == key
        ]
    except OSError:
        catalogue = []
    gallery_dir = _SKILL_DIR / "examples" / "gallery"
    try:
        gallery = [
            entry
            for entry in json.loads((gallery_dir / "index.json").read_text())
            if entry["provider"] == key
        ]
    except OSError:
        gallery = []
    if example:
        entry = next((e for e in gallery if e["name"] == example), None)
        if entry is None:
            names = ", ".join(e["name"] for e in gallery) or "none"
            raise McpServiceError(
                f"Unknown {key} gallery example {example!r}. Available: {names}."
            )
        import yaml

        annotations = yaml.safe_load(
            (gallery_dir / f"{example}.annotations.yml").read_text()
        )
        return {
            "provider": key,
            "example": example,
            "description": entry["description"],
            "graph": json.loads((gallery_dir / f"{example}.tvg.json").read_text()),
            "render_graph_args": _gallery_render_args(annotations),
            "next_step": (
                "Adapt this design to the request: rename, add and remove "
                "services, keep its zones, subnets, endpoints and shared "
                "services. Adapt render_graph_args the same way (every node "
                "they name must stay in the graph) and pass them to "
                "render_graph with the graph."
            ),
        }
    if pattern:
        entry = next((e for e in catalogue if e["name"] == pattern), None)
        if entry is None:
            names = ", ".join(e["name"] for e in catalogue) or "none"
            raise McpServiceError(
                f"Unknown {key} pattern {pattern!r}. Available: {names}."
            )
        return {
            "provider": key,
            "pattern": pattern,
            "description": entry["description"],
            "graph": json.loads((patterns_dir / f"{pattern}.tvg.json").read_text()),
        }
    try:
        rules = (_SKILL_DIR / "references" / "graph-format.md").read_text()
        types_doc = (_SKILL_DIR / "references" / "node-types.md").read_text()
        examples = {
            name: json.loads((_SKILL_DIR / "examples" / f"{name}.tvg.json").read_text())
            for name in _EXAMPLES[key]
        }
    except OSError as e:
        raise McpServiceError(
            f"The TerraVision guide files are missing from this installation: {e}"
        ) from e
    node_types = sorted(
        t
        for t in re.findall(r"`([a-z][a-z0-9_]*)`", types_doc)
        if t.startswith(_TYPE_PREFIXES[key])
    )
    setup = setup_status()
    next_step = (
        "Start from the closest example, keep its structure (zones, public "
        "and private subnets, internet path, shared services), use the most "
        "specific node types, then call render_graph with a title. If a "
        "gallery design below is close to the request, fetch it with "
        "diagram_guide(provider, example=<name>) and start from it instead: "
        "it comes with CIDR ranges, arrow labels and flows. If a pattern "
        "matches the services asked for, fetch it with "
        "diagram_guide(provider, pattern=<name>) and follow it too. "
        + _ZONE_HINTS[key]
        + " Before rendering, check the graph against the request: every "
        "service asked for is there with its specific type, each zone has its "
        "copies, and every node sits in the container you meant."
    )
    if not setup["ready_for_graphs"]:
        next_step = (
            "Graphviz or Git is missing, so diagrams cannot be drawn yet. Tell "
            "the user what to install (see setup.install) and to restart the "
            "app afterwards, before drafting the graph. " + next_step
        )
    return {
        "provider": key,
        "setup": setup,
        "rules": rules,
        "examples": examples,
        "node_types": node_types,
        "gallery": [
            {"name": e["name"], "title": e["title"], "description": e["description"]}
            for e in gallery
        ],
        "patterns": [
            {"name": e["name"], "description": e["description"]} for e in catalogue
        ],
        "next_step": next_step,
    }


# How each cloud draws resources that span availability zones, for next_step.
_ZONE_HINTS = {
    "aws": "AWS subnets are zonal: in a multi-AZ design, give every resource "
    "that spans zones (load balancer, NAT gateway, compute tier, Multi-AZ "
    "database) one numbered copy in each zone's subnet.",
    "azure": "Azure subnets span zones: draw zone-redundant services once in "
    "their subnet, and put per-zone instances in tv_azurerm_zone boxes inside "
    "it.",
    "gcp": "GCP subnets are regional: draw regional services (load balancers, "
    "managed instance groups, Cloud NAT) once, and put per-zone instances in "
    "tv_gcp_zone boxes inside the subnet.",
}


_VALIDATOR: Any = None


def graph_warnings(graph: Dict[str, List[str]]) -> List[str]:
    """Return the skill validator's warnings for a graph.

    Things that draw, but not as the graph reads: an unknown type (a blank
    icon, with the closest supported types suggested), arrows to containers
    or shared services that are not drawn, a node listed in two boxes. The
    validator ships with the skill in the package, so the MCP server and the
    skill's command-line check give the same advice. Best effort: returns an
    empty list if the validator cannot be loaded.
    """
    global _VALIDATOR
    if _VALIDATOR is None:
        import importlib.util

        path = _SKILL_DIR / "scripts" / "validate_graph.py"
        if not path.is_file():
            return []
        spec = importlib.util.spec_from_file_location(
            "terravision_validate_graph", path
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _VALIDATOR = module
    try:
        return list(_VALIDATOR.warnings(graph))
    except Exception:  # noqa: BLE001 - advice must never fail a render
        return []


def setup_status() -> Dict[str, Any]:
    """Report whether the programs TerraVision needs are installed.

    Graphviz (dot, neato and gvpr, with neato's layout engine on Linux) and
    Git are needed for every diagram; Terraform or OpenTofu only for drawing
    from Terraform code. Uses the same checks as a diagram call, including
    finding Graphviz in its standard folders when it is not on PATH, so an
    agent can tell the user what to install before drafting anything.
    Installed extensions cannot check this themselves: Claude Desktop's
    "requirements met" only covers the operating system and Python.
    """
    import shutil

    from modules.helpers import (
        DEPENDENCIES,
        _get_os_family,
        restore_tool_paths,
        neato_engine_error,
    )

    restore_tool_paths()
    missing_graphviz = [e for e in ("dot", "neato", "gvpr") if not shutil.which(e)]
    engine_error = None if missing_graphviz else neato_engine_error()
    if missing_graphviz:
        graphviz = "missing: " + ", ".join(missing_graphviz)
    elif engine_error:
        graphviz = (
            f"neato layout engine missing ({engine_error}); on Ubuntu 26.04+ and "
            "Debian testing: sudo apt install libgvplugin-neato-layout8"
        )
    else:
        graphviz = "ok"
    git = "ok" if shutil.which("git") else "missing"
    engine = next((e for e in ("terraform", "tofu") if shutil.which(e)), None)
    terraform = (
        f"ok ({engine})"
        if engine
        else "not found: only needed for drawing from Terraform code"
    )

    os_family = _get_os_family()
    install = []
    for key, needed in (
        ("graphviz", graphviz != "ok" and not engine_error),
        ("git", git != "ok"),
        ("terraform", engine is None),
    ):
        if needed:
            hints = DEPENDENCIES[key]["install"]
            install += hints.get(os_family, hints["default"])
    status: Dict[str, Any] = {
        "graphviz": graphviz,
        "git": git,
        "terraform": terraform,
        "ready_for_graphs": graphviz == "ok" and git == "ok",
        "ready_for_terraform": graphviz == "ok" and git == "ok" and engine is not None,
    }
    if install:
        status["install"] = install
    return status
