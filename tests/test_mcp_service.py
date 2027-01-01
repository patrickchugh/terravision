"""Unit tests for the MCP service layer.

These deliberately avoid importing the ``mcp`` package so the suite runs on a
default install without the optional ``[mcp]`` extra. Everything covered here
concerns running the pipeline inside a long-lived server process rather than a
one-shot CLI: stdout isolation, exit containment, and global state restoration.
"""

import contextlib
import io
import os
import sys
from pathlib import Path

import click
import pytest

import modules.drawing as drawing
import modules.helpers as helpers
from modules.helpers import TerravisionError
from modules.mcp_service import (
    McpServiceError,
    _guarded,
    _provider_suffixed,
    _restored_globals,
    _validate_outfile,
    get_output_dir,
    run_diagram,
    run_render_graph,
    set_output_dir,
    supported_formats,
)


@pytest.fixture(autouse=True)
def _restore_output_dir():
    """Keep the module-level output directory from leaking between tests."""
    import modules.mcp_service as mcp_service

    original = mcp_service._OUTPUT_DIR
    yield
    mcp_service._OUTPUT_DIR = original


# ── Output filename validation (path safety) ──────────────────────────


@pytest.mark.parametrize(
    "name",
    ["architecture", "my-diagram", "diagram_v2", "a.b"],
)
def test_validate_outfile_accepts_plain_names(name):
    assert _validate_outfile(name) == name


@pytest.mark.parametrize(
    "name, expected",
    [
        ("/home/me/project/three_tier", "three_tier"),
        ("C:\\Users\\me\\diagram", "diagram"),
        ("sub/name", "name"),
        ("sub\\name", "name"),
        ("../evil", "evil"),
        ("../../etc/passwd", "passwd"),
        ("architecture.png", "architecture"),
        ("orders.tvg.json", "orders"),
        ("orders.drawio", "orders"),
        ("D:architecture", "architecture"),
    ],
)
def test_validate_outfile_keeps_only_the_name(name, expected):
    """Coding agents pass paths; only the last part is used, so files still
    land in the output directory, whatever the path says. Both separators
    count on every platform, so an agent gets the same answer on any host."""
    assert _validate_outfile(name) == expected


@pytest.mark.parametrize("name", ["", "   ", "..", "/", "sub/", ".png", ".hidden"])
def test_validate_outfile_rejects_names_left_empty_or_hidden(name):
    with pytest.raises(McpServiceError):
        _validate_outfile(name)


def test_validate_outfile_strips_surrounding_whitespace():
    assert _validate_outfile("  architecture  ") == "architecture"


# ── Output directory ──────────────────────────────────────────────────


def test_set_output_dir_creates_and_resolves(tmp_path):
    target = tmp_path / "out" / "nested"
    resolved = set_output_dir(str(target))
    assert resolved == target.resolve()
    assert resolved.is_dir()
    assert get_output_dir() == target.resolve()


def test_set_output_dir_defaults_to_cwd():
    assert set_output_dir(None) == Path.cwd().resolve()


def test_set_output_dir_rejects_a_file(tmp_path):
    afile = tmp_path / "file.txt"
    afile.write_text("x")
    with pytest.raises(McpServiceError):
        set_output_dir(str(afile))


# ── Supported formats ─────────────────────────────────────────────────


def test_supported_formats_includes_graphviz_and_drawio():
    formats = supported_formats()
    assert "drawio" in formats
    for expected in ("png", "svg", "pdf", "dot"):
        assert expected in formats


def test_supported_formats_tracks_canvas():
    """The list is read from Canvas rather than duplicated in the service."""
    from resource_classes import Canvas

    for fmt in getattr(Canvas, "_Canvas__outformats", ()):
        assert fmt in supported_formats()


# ── Exit containment ──────────────────────────────────────────────────


def test_guarded_converts_system_exit():
    """sys.exit() in the pipeline must not terminate the server."""
    with pytest.raises(McpServiceError) as excinfo:
        with _guarded(change_dir=False):
            sys.exit(2)
    assert "exit code 2" in str(excinfo.value)


def test_system_exit_error_replays_the_cause():
    """The reason must reach the caller, not just the server log.

    Modelled on a real run: a source using live AWS data sources fails at
    plan time with a credentials error. Without the tail, the agent receives
    only "aborted" and has to re-run Terraform by hand to learn why.
    """
    with pytest.raises(McpServiceError) as excinfo:
        with _guarded(change_dir=False):
            click.echo("Error: No valid credential sources found")
            click.echo('  with provider["registry.terraform.io/hashicorp/aws"],')
            sys.exit(1)

    message = str(excinfo.value)
    assert "No valid credential sources found" in message
    assert "hashicorp/aws" in message


def test_system_exit_tail_strips_ansi_colour():
    """Pipeline errors are colourised; escape codes must not leak through."""
    with pytest.raises(McpServiceError) as excinfo:
        with _guarded(change_dir=False):
            sys.stdout.write("\x1b[31m\x1b[1mERROR: something broke\x1b[0m\n")
            sys.exit(1)
    message = str(excinfo.value)
    assert "ERROR: something broke" in message
    assert "\x1b[" not in message


def test_system_exit_tail_is_bounded():
    """A chatty pipeline must not paste thousands of lines into one error."""
    with pytest.raises(McpServiceError) as excinfo:
        with _guarded(change_dir=False):
            for i in range(5000):
                click.echo(f"line {i}")
            sys.exit(1)

    message = str(excinfo.value)
    assert len(message.splitlines()) < 30
    assert "line 4999" in message  # keeps the most recent, not the oldest
    assert "line 0" not in message


def test_system_exit_without_output_still_reports():
    with pytest.raises(McpServiceError) as excinfo:
        with _guarded(change_dir=False):
            sys.exit(3)
    message = str(excinfo.value)
    assert "exit code 3" in message
    assert "No further detail" in message


def test_tee_still_writes_through_to_the_log():
    """Capturing the tail must not stop output reaching the server log."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        with pytest.raises(McpServiceError):
            with _guarded(change_dir=False):
                click.echo("diagnostic detail")
                sys.exit(1)
    assert "diagnostic detail" in err.getvalue()


def test_guarded_converts_terravision_error():
    with pytest.raises(McpServiceError) as excinfo:
        with _guarded(change_dir=False):
            raise TerravisionError("plan produced no resources")
    assert str(excinfo.value) == "plan produced no resources"


def test_guarded_converts_unexpected_exception():
    with pytest.raises(McpServiceError) as excinfo:
        with _guarded(change_dir=False):
            raise KeyError("graphdict")
    assert "KeyError" in str(excinfo.value)


def test_guarded_passes_through_service_error():
    """An already-typed error keeps its message rather than being re-wrapped."""
    with pytest.raises(McpServiceError) as excinfo:
        with _guarded(change_dir=False):
            raise McpServiceError("already formatted")
    assert str(excinfo.value) == "already formatted"


def test_guarded_releases_lock_after_failure():
    """A failed call must not deadlock every subsequent one."""
    for _ in range(3):
        with pytest.raises(McpServiceError):
            with _guarded(change_dir=False):
                raise TerravisionError("boom")
    with _guarded(change_dir=False):
        pass


# ── stdout isolation ──────────────────────────────────────────────────


def test_guarded_keeps_stdout_clean():
    """Pipeline chatter must never reach stdout; it carries JSON-RPC."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        with _guarded(change_dir=False):
            click.echo("progress message")
            print("raw print")
    assert out.getvalue() == ""
    assert "progress message" in err.getvalue()
    assert "raw print" in err.getvalue()


def test_guarded_keeps_stdout_clean_on_failure():
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        with pytest.raises(McpServiceError):
            with _guarded(change_dir=False):
                click.echo("about to fail")
                raise TerravisionError("boom")
    assert out.getvalue() == ""


# ── Global state restoration ──────────────────────────────────────────


def test_restored_globals_restores_rendering_options():
    drawing.DIAGRAM_FONTSIZE = None
    drawing.DIAGRAM_ICONSIZE = None
    helpers.USE_TF_NAMES = False
    helpers.USE_RESOURCE_NAMES = False

    with _restored_globals():
        drawing.DIAGRAM_FONTSIZE = 72
        drawing.DIAGRAM_ICONSIZE = 256
        helpers.USE_TF_NAMES = True
        helpers.USE_RESOURCE_NAMES = True

    assert drawing.DIAGRAM_FONTSIZE is None
    assert drawing.DIAGRAM_ICONSIZE is None
    assert helpers.USE_TF_NAMES is False
    assert helpers.USE_RESOURCE_NAMES is False


def test_restored_globals_restores_on_exception():
    drawing.DIAGRAM_FONTSIZE = None
    with pytest.raises(McpServiceError):
        with _guarded(change_dir=False):
            drawing.DIAGRAM_FONTSIZE = 99
            raise McpServiceError("boom")
    assert drawing.DIAGRAM_FONTSIZE is None


def test_consecutive_calls_do_not_contaminate_each_other():
    """The leak this guards against is options bleeding across requests."""
    drawing.DIAGRAM_FONTSIZE = None
    helpers.USE_TF_NAMES = False

    with _guarded(change_dir=False):
        drawing.DIAGRAM_FONTSIZE = 48
        helpers.USE_TF_NAMES = True

    observed = {}
    with _guarded(change_dir=False):
        observed["fontsize"] = drawing.DIAGRAM_FONTSIZE
        observed["use_tf_names"] = helpers.USE_TF_NAMES

    assert observed == {"fontsize": None, "use_tf_names": False}


def test_restored_globals_clears_diagram_contextvar():
    from resource_classes import getdiagram, setdiagram

    setdiagram("sentinel")
    with _restored_globals():
        pass
    assert getdiagram() is None
    setdiagram(None)


# ── Working directory handling ────────────────────────────────────────


def test_guarded_runs_inside_output_dir_and_restores_cwd(tmp_path):
    target = set_output_dir(str(tmp_path / "generated"))
    before = Path.cwd()
    with _guarded() as outdir:
        assert outdir == target
        assert Path.cwd() == target
    assert Path.cwd() == before


def test_guarded_restores_cwd_on_failure(tmp_path):
    set_output_dir(str(tmp_path / "generated"))
    before = Path.cwd()
    with pytest.raises(McpServiceError):
        with _guarded():
            raise TerravisionError("boom")
    assert Path.cwd() == before


def test_guarded_without_change_dir_leaves_cwd_alone(tmp_path):
    set_output_dir(str(tmp_path / "generated"))
    before = Path.cwd()
    with _guarded(change_dir=False) as outdir:
        assert outdir is None
        assert Path.cwd() == before
    assert Path.cwd() == before


# ── Provider suffix parity with the CLI ───────────────────────────────


def test_provider_suffix_skipped_without_detection():
    """`draw` only suffixes when provider_detection is present.

    A replayed tfdata.json carries no detection block, and the CLI leaves the
    filename untouched in that case. Matching this is what keeps MCP output
    paths identical to the equivalent command.
    """
    assert _provider_suffixed("architecture", {}) == "architecture"
    assert _provider_suffixed("architecture", {"provider_detection": {}}) == (
        "architecture"
    )


def test_provider_suffix_applied_with_detection():
    tfdata = {"provider_detection": {"primary_provider": "gcp"}}
    assert _provider_suffixed("architecture", tfdata) == "architecture-gcp"


def test_provider_suffix_defaults_to_aws():
    tfdata = {"provider_detection": {"detected": True}}
    assert _provider_suffixed("architecture", tfdata) == "architecture-aws"


def test_provider_suffix_not_applied_twice():
    tfdata = {"provider_detection": {"primary_provider": "azure"}}
    assert _provider_suffixed("architecture-azure", tfdata) == "architecture-azure"


# ── Working directory survives the pipeline ───────────────────────────
#
# Regression: tf_initplan() ends with os.chdir(START_DIR), where START_DIR is
# captured at tfwrapper import time. That is the server's launch directory,
# not the output directory _in_output_dir() entered, so a real Terraform
# source used to leave the cwd stranded -- the diagram was written next to the
# server and then reported as missing. A .json replay never reaches tfwrapper,
# so the original tests, which all used replay fixtures, could not catch it.


def _stub_pipeline(monkeypatch, strand_to):
    """Make _compile's pipeline chdir away, as tfwrapper does."""
    import terravision.terravision as tv

    monkeypatch.setattr(tv, "preflight_check", lambda *args, **kwargs: None)

    def fake_compile(*args, **kwargs):
        os.chdir(strand_to)
        return {"graphdict": {"aws_instance.web": []}, "meta_data": {}}

    monkeypatch.setattr(tv, "compile_tfdata", fake_compile)


def test_compile_restores_cwd_when_pipeline_strands_it(tmp_path, monkeypatch):
    import modules.mcp_service as mcp_service

    strand = tmp_path / "elsewhere"
    strand.mkdir()
    outdir = set_output_dir(str(tmp_path / "generated"))
    _stub_pipeline(monkeypatch, strand)
    monkeypatch.setattr(mcp_service, "_check_binaries", lambda *args, **kwargs: None)

    with _guarded():
        mcp_service._compile(
            "some/terraform/dir", None, "default", "", "", "", False, False
        )
        # Without the fix this is `strand`, and the renderer would write
        # the diagram there instead of into the output directory.
        assert Path.cwd() == outdir


def test_cwd_restored_even_when_pipeline_raises(tmp_path, monkeypatch):
    import modules.mcp_service as mcp_service
    import terravision.terravision as tv

    strand = tmp_path / "elsewhere"
    strand.mkdir()
    outdir = set_output_dir(str(tmp_path / "generated"))
    monkeypatch.setattr(mcp_service, "_check_binaries", lambda *args, **kwargs: None)
    monkeypatch.setattr(tv, "preflight_check", lambda *args, **kwargs: None)

    def failing_compile(*args, **kwargs):
        os.chdir(strand)
        raise TerravisionError("plan failed")

    monkeypatch.setattr(tv, "compile_tfdata", failing_compile)

    with _guarded():
        with pytest.raises(TerravisionError):
            mcp_service._compile(
                "some/terraform/dir", None, "default", "", "", "", False, False
            )
        assert Path.cwd() == outdir


def test_outer_cwd_still_restored_after_a_stranding_call(tmp_path, monkeypatch):
    """The process must not be left inside the output dir either."""
    import modules.mcp_service as mcp_service

    strand = tmp_path / "elsewhere"
    strand.mkdir()
    set_output_dir(str(tmp_path / "generated"))
    _stub_pipeline(monkeypatch, strand)
    monkeypatch.setattr(mcp_service, "_check_binaries", lambda *args, **kwargs: None)

    before = Path.cwd()
    with _guarded():
        mcp_service._compile(
            "some/terraform/dir", None, "default", "", "", "", False, False
        )
    assert Path.cwd() == before


# ── External dependency checks ────────────────────────────────────────
#
# helpers.check_dependencies() calls exit(1) when a binary is missing, which
# _guarded can only report as a generic abort that blames the Terraform plan.
# An MCP server is especially prone to this: it is spawned by a client and
# inherits that client's environment, so a client started before PATH last
# changed hands down a stale copy.


def test_missing_binaries_reported_with_names(monkeypatch):
    import modules.mcp_service as mcp_service

    monkeypatch.setattr(
        mcp_service, "_missing_binaries", lambda *args, **kwargs: ["dot", "terraform"]
    )
    with pytest.raises(McpServiceError) as excinfo:
        mcp_service._check_binaries()

    message = str(excinfo.value)
    assert "dot" in message and "terraform" in message
    assert "stale" in message.lower()


def test_binary_check_passes_when_all_present(monkeypatch):
    import modules.mcp_service as mcp_service

    monkeypatch.setattr(mcp_service, "_missing_binaries", lambda *args, **kwargs: [])
    mcp_service._check_binaries()  # must not raise


def test_missing_binaries_deduplicates(monkeypatch):
    import modules.mcp_service as mcp_service

    monkeypatch.setattr(
        mcp_service, "_missing_binaries", lambda *args, **kwargs: ["dot", "dot", "gvpr"]
    )
    with pytest.raises(McpServiceError) as excinfo:
        mcp_service._check_binaries()
    assert str(excinfo.value).count("dot") == 1


def test_missing_binaries_uses_the_shared_dependency_table(monkeypatch):
    """The list must track helpers.DEPENDENCIES, not a private copy."""
    import modules.mcp_service as mcp_service

    monkeypatch.setattr("shutil.which", lambda exe: None)
    missing = mcp_service._missing_binaries()
    assert {"dot", "gvpr", "git"} <= set(missing)


def test_binary_failure_is_not_reported_as_a_plan_failure(monkeypatch):
    """Regression: the generic abort text misattributed a PATH problem."""
    import modules.mcp_service as mcp_service

    monkeypatch.setattr(
        mcp_service, "_missing_binaries", lambda *args, **kwargs: ["dot"]
    )
    with pytest.raises(McpServiceError) as excinfo:
        mcp_service._check_binaries()
    assert "could not produce a plan" not in str(excinfo.value)


# ── Argument validation happens before any pipeline work ──────────────


def test_run_diagram_rejects_unknown_format_without_running_pipeline():
    """Bad arguments must fail fast, not after a multi-minute plan."""
    with pytest.raises(McpServiceError) as excinfo:
        run_diagram("/nonexistent/source", format="notaformat")
    assert "Unsupported format" in str(excinfo.value)


def test_run_diagram_rejects_an_empty_outfile_without_running_pipeline():
    with pytest.raises(McpServiceError, match="outfile must name a file"):
        run_diagram("/nonexistent/source", format="png", outfile="..")


def test_run_render_graph_inline(tmp_path):
    """A graph passed inline renders without Terraform and reports its size."""
    set_output_dir(str(tmp_path))
    result = run_render_graph(
        {
            "tv_aws_users.u": ["aws_lambda_function.api"],
            "aws_lambda_function.api": ["aws_dynamodb_table.t"],
        },
        format="svg",
        outfile="t",
    )
    assert result["node_count"] == 3 and result["edge_count"] == 2
    assert result["provider"] == "aws"
    assert Path(result["path"]) == tmp_path / "t.dot.svg"
    assert Path(result["path"]).exists()
    assert (tmp_path / "t.tvg.json").exists()


def test_run_render_graph_rejects_bad_address(tmp_path):
    set_output_dir(str(tmp_path))
    with pytest.raises(McpServiceError):
        run_render_graph({"not-an-address": []})


def test_run_render_graph_rejects_bad_connection(tmp_path):
    """Targets are validated too, not only the keys."""
    set_output_dir(str(tmp_path))
    with pytest.raises(McpServiceError, match="oops"):
        run_render_graph({"aws_s3_bucket.a": ["oops"]})


def test_run_render_graph_does_not_mutate_callers_graph(tmp_path, monkeypatch):
    """Leaf nodes are added to a copy, never to the dict the caller passed."""
    import modules.mcp_service as mcp_service

    set_output_dir(str(tmp_path))
    monkeypatch.setattr(
        mcp_service, "run_diagram", lambda *args, **kwargs: {"provider": "aws"}
    )
    graph = {"aws_lambda_function.api": ["aws_dynamodb_table.t"]}
    result = run_render_graph(graph, outfile="t")
    assert graph == {"aws_lambda_function.api": ["aws_dynamodb_table.t"]}
    assert result["node_count"] == 2


@pytest.mark.parametrize(
    "bad", ["Foo.bar", "aws_s3_bucket.my.bucket", "aws-s3.x", "aws_s3_bucket.a b"]
)
def test_run_render_graph_rejects_addresses_the_schema_rejects(tmp_path, bad):
    """The MCP path applies the same address pattern as the published schema."""
    set_output_dir(str(tmp_path))
    with pytest.raises(McpServiceError):
        run_render_graph({bad: []})


def test_run_render_graph_accepts_real_graphdata_addresses(tmp_path, monkeypatch):
    """Whatever `terravision graphdata` emits must round-trip: module keys with
    indexes, double indexes, numbered copies and provider-less tv_ types."""
    import modules.mcp_service as mcp_service

    set_output_dir(str(tmp_path))
    monkeypatch.setattr(
        mcp_service, "run_diagram", lambda *args, **kwargs: {"provider": "aws"}
    )
    graph = {
        'module.az1_subnets["data-1"].aws_subnet.this': ["tv_blank.empty~1"],
        'module.lb.aws_lb_target_group.default["default"][default]~1': [],
    }
    assert run_render_graph(graph, outfile="t")["node_count"] == 3


def test_node_address_pattern_is_shared_with_schema_and_validator():
    """One rule in three places: MCP code, JSON Schema, skill validator."""
    import importlib.util
    import json

    import modules.mcp_service as mcp_service

    root = Path(__file__).resolve().parents[1]
    schema = json.loads(
        (root / "docs/schemas/terravision-graph-1.0.schema.json").read_text()
    )
    assert (
        mcp_service._NODE_ADDRESS.pattern == schema["$defs"]["nodeAddress"]["pattern"]
    )
    spec = importlib.util.spec_from_file_location(
        "validate_graph",
        root / "skills/terravision-cloud-diagrams/scripts/validate_graph.py",
    )
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    assert validator.ADDRESS.pattern == mcp_service._NODE_ADDRESS.pattern


def _load_skill_validator():
    import importlib.util

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "validate_graph",
        root / "skills/terravision-cloud-diagrams/scripts/validate_graph.py",
    )
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    return validator


def test_provider_prefixes_are_shared_with_validator():
    from modules import provider_detector

    validator = _load_skill_validator()
    assert validator.PROVIDER_PREFIXES == {
        **provider_detector.TV_PROVIDER_PREFIXES,
        **provider_detector.PROVIDER_PREFIXES,
    }
    assert validator.MODULE_PATH.pattern == provider_detector._MODULE_PATH.pattern


def test_validator_flags_mixed_providers():
    validator = _load_skill_validator()
    problems = validator.validate({"tv_aws_users.u": ["google_storage_bucket.b"]})
    assert any("Graph mixes aws_* and google_* resources" in p for p in problems)
    assert validator.validate({"tv_aws_users.u": ["aws_s3_bucket.b"]}) == []


def test_render_graph_refuses_mixed_providers(tmp_path):
    import modules.mcp_service as mcp_service

    set_output_dir(str(tmp_path))
    with pytest.raises(McpServiceError, match="Graph mixes"):
        mcp_service.run_render_graph(
            {"aws_lambda_function.fn": ["azurerm_storage_account.sa"]}
        )


def test_render_graph_passes_title(tmp_path):
    import modules.mcp_service as mcp_service

    set_output_dir(str(tmp_path))
    result = mcp_service.run_render_graph(
        {"aws_lambda_function.api": ["aws_dynamodb_table.orders"]},
        format="dot",
        outfile="titled",
        title="Order Platform",
    )
    assert 'label="Order Platform"' in Path(result["path"]).read_text()


def test_interactive_page_offers_the_options_not_yet_used():
    from modules.mcp_service import _interactive_next_step

    both = _interactive_next_step(False, False)
    assert "statefile" in both and "security" in both
    assert "never open or paste the state" in both
    only_security = _interactive_next_step(True, False)
    assert "statefile" not in only_security and "security" in only_security
    assert _interactive_next_step(True, True) is None


@pytest.mark.skipif(sys.platform == "win32", reason="links need admin rights")
@pytest.mark.parametrize(
    "name",
    ["d.tvg.json", "d.annotations.yml", "d.dot", "d.dot.png", "d.dot.svg", "d.drawio"],
)
def test_a_link_in_the_output_folder_is_never_written_through(tmp_path, name):
    import modules.mcp_service as mcp_service

    outdir, outside = tmp_path / "out", tmp_path / "outside"
    outdir.mkdir()
    outside.write_text("keep me")
    (outdir / name).symlink_to(outside)
    mcp_service.set_output_dir(str(outdir))
    with pytest.raises(McpServiceError, match="is a link"):
        run_render_graph({"aws_s3_bucket.a": []}, outfile="d")
    assert outside.read_text() == "keep me"
    assert [p.name for p in outdir.iterdir()] == [name]
    with pytest.raises(McpServiceError):
        mcp_service._rendered_file(str(outside))


@pytest.mark.skipif(sys.platform == "win32", reason="links need admin rights")
def test_link_check_covers_provider_names_but_not_other_diagrams(tmp_path):
    from modules.mcp_service import _refuse_links

    (tmp_path / "other.dot.png").symlink_to(tmp_path / "x")
    (tmp_path / "d2.dot.png").symlink_to(tmp_path / "x")
    _refuse_links(tmp_path, "d")
    (tmp_path / "d-aws.html").symlink_to(tmp_path / "x")
    with pytest.raises(McpServiceError, match="d-aws.html is a link"):
        _refuse_links(tmp_path, "d")
