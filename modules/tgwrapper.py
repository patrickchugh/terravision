"""Terragrunt wrapper for executing terragrunt commands and parsing output.

Handles detection of Terragrunt sources, execution of terragrunt init/plan/graph,
multi-module plan merging, and cross-module dependency linking via HCL parsing.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Tuple

import click

import modules.helpers as helpers
import modules.tfwrapper as tfwrapper

MIN_TERRAGRUNT_VERSION = "0.50.0"


def _tg_env() -> dict:
    """Build environment for all terragrunt subprocess calls.

    Sets TF_CLI_ARGS_init=-reconfigure so that ANY terraform init
    triggered by Terragrunt (explicit or auto-init for dependencies)
    accepts the local backend override without prompting for migration.
    Sets TF_INPUT=false to prevent interactive prompts.

    Points Terragrunt at the same binary TerraVision uses (--engine). Terragrunt
    defaults to OpenTofu when it is on PATH, while TerraVision prefers
    Terraform, so with both installed the plan was written by one and read by
    the other: "plan files cannot be transferred between different Terraform
    versions". A binary the user already chose for Terragrunt is left alone.
    """
    env = dict(os.environ)
    env["TF_CLI_ARGS_init"] = "-reconfigure"
    env["TF_INPUT"] = "false"
    if not env.get("TG_TF_PATH") and not env.get("TERRAGRUNT_TFPATH"):
        binary = helpers.get_tf_binary()
        tf_path = shutil.which(binary) or binary
        env["TG_TF_PATH"] = tf_path  # Terragrunt 0.73+
        env["TERRAGRUNT_TFPATH"] = tf_path  # Terragrunt 0.50 to 0.72
    return env


def _tg_debug(message: str) -> None:
    """Print a --debug message in the colour these use."""
    click.echo(click.style(message, fg="magenta"))


def _override_file_lines(cache_dir: str) -> List[str]:
    """Snapshot of TerraVision's override file, with its content."""
    override_path = os.path.join(cache_dir, "terravision_override.tf")
    if not os.path.exists(override_path):
        return ["  override file: MISSING"]
    try:
        with open(override_path) as f:
            content = f.read()
    except OSError as e:
        return [f"  override file: EXISTS (read error: {e})"]
    return [f"  override file: EXISTS ({len(content)} bytes)\n    content: {content!r}"]


def _backend_file_lines(cache_dir: str) -> List[str]:
    """Snapshot of backend.tf as it currently sits in the cache.

    Shows whether terragrunt regenerated it between checkpoints.
    """
    backend_tf = os.path.join(cache_dir, "backend.tf")
    if not os.path.exists(backend_tf):
        return ["  backend.tf: MISSING"]
    try:
        with open(backend_tf) as f:
            content = f.read()
    except OSError as e:
        return [f"  backend.tf: EXISTS (read error: {e})"]
    lines = [f"  backend.tf: EXISTS ({len(content)} bytes)"]
    # Extract just the backend "TYPE" line for at-a-glance comparison
    m = re.search(r'backend\s+"(\w+)"', content)
    if m:
        lines.append(f"    backend type in file: {m.group(1)}")
    return lines


def _stored_state_line(label: str, path: str) -> str:
    """Backend type recorded in one of terraform's own state files."""
    if not os.path.exists(path):
        return f"  stored state ({label}): MISSING ({path})"
    try:
        with open(path) as f:
            state = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        return f"  stored state ({label}): exists, read error: {e}"
    backend = state.get("backend", {})
    return (
        f"  stored .terraform/terraform.tfstate ({label}): "
        f"backend.type={backend.get('type')!r}"
    )


def _stored_state_lines(cache_dir: str) -> List[str]:
    """Snapshot of terraform's stored backend state.

    terravision sets TF_DATA_DIR to a temp dir, so terraform stores
    .terraform/terraform.tfstate there rather than in the cache dir. Check
    both locations to be safe.
    """
    candidates = []
    tf_data_dir = os.environ.get("TF_DATA_DIR", "")
    if tf_data_dir:
        candidates.append(
            ("TF_DATA_DIR", os.path.join(tf_data_dir, "terraform.tfstate"))
        )
    candidates.append(
        ("cache_dir", os.path.join(cache_dir, ".terraform", "terraform.tfstate"))
    )
    return [_stored_state_line(label, path) for label, path in candidates]


def _tf_files_line(cache_dir: str) -> str:
    """Names of the .tf files in the cache folder.

    Shows if terragrunt added, removed, or regenerated any between checkpoints.
    """
    try:
        tf_files = sorted(f for f in os.listdir(cache_dir) if f.endswith(".tf"))
    except OSError as e:
        return f"  .tf files in cache_dir: read error: {e}"
    return f"  .tf files in cache_dir: {tf_files}"


def _terragrunt_cache_root(cache_dir: str) -> str:
    """The .terragrunt-cache folder that *cache_dir* is in, or ""."""
    folder = cache_dir
    while folder and os.path.basename(folder) != ".terragrunt-cache":
        parent = os.path.dirname(folder)
        if parent == folder:
            return ""
        folder = parent
    return folder


def _cache_folder_line(
    folder: str, files: List[str], cache_root: str, cache_dir: str
) -> str:
    """One folder of the cache: what Terragrunt and TerraVision put in it."""
    marker_files = sorted(
        f
        for f in files
        if f in ("backend.tf", "provider.tf") or f.endswith("_override.tf")
    )
    has_state = os.path.exists(os.path.join(folder, ".terraform", "terraform.tfstate"))
    picked = " [PICKED]" if folder == cache_dir else ""
    return (
        f"    {os.path.relpath(folder, cache_root)}{picked}: "
        f"markers={marker_files} has_local_state={has_state}"
    )


def _cache_tree_lines(cache_dir: str) -> List[str]:
    """Every folder in the .terragrunt-cache tree that contains .tf files.

    If we picked the wrong cache subdir, the right one will show up here as a
    sibling that has its own backend.tf, .terraform state, or override file.
    Issue #114: critical for telling "wrong cache dir picked" apart from
    "override gets removed mid-run".
    """
    cache_root = _terragrunt_cache_root(cache_dir)
    if not cache_root or not os.path.isdir(cache_root):
        return []
    folders = []
    for root, dirs, files in os.walk(cache_root):
        dirs[:] = [d for d in dirs if d != ".terraform"]
        if any(f.endswith(".tf") for f in files):
            folders.append(_cache_folder_line(root, files, cache_root, cache_dir))
    return [
        f"  all .tf-containing dirs in .terragrunt-cache ({len(folders)} found):",
        *folders,
    ]


def _tg_debug_snapshot(label: str, cache_dir: str, debug: bool) -> None:
    """Print a one-section diagnostic snapshot of cache + backend state.

    Used at checkpoints (after init, before plan, after plan) to pinpoint
    when/where the override file or stored backend state changes. Only
    fires under --debug. Issue #114: lgg42 reports the backend type
    "keeps changing" between init and plan in his environment; we can't
    reproduce locally, so this dumps the relevant on-disk state at each
    transition so a remote reporter can hand us conclusive evidence.
    """
    if not debug:
        return
    lines = [
        f"\n--- [tg-debug] {label} ---",
        f"  cache_dir: {cache_dir}",
        f"  TF_DATA_DIR: {os.environ.get('TF_DATA_DIR', '<unset>')}",
        *_override_file_lines(cache_dir),
        *_backend_file_lines(cache_dir),
        *_stored_state_lines(cache_dir),
        _tf_files_line(cache_dir),
        *_cache_tree_lines(cache_dir),
    ]
    _tg_debug("\n".join(lines))


def _generated_files(cache_root: str) -> List[Tuple[str, str, bool]]:
    """Files in the cache that Terragrunt may have generated.

    Returns:
        (folder, file name, whether the Terragrunt signature is in it) of each
    """
    found = []
    for root, dirs, files in os.walk(cache_root):
        dirs[:] = [d for d in dirs if d != ".terraform"]
        for gen_file in ("backend.tf", "provider.tf"):
            if gen_file not in files:
                continue
            try:
                with open(os.path.join(root, gen_file)) as f:
                    head = f.read(200)
            except OSError:
                continue
            found.append((root, gen_file, "Terragrunt" in head))
    return found


def _first_download_folder(cache_root: str) -> str:
    """The first <hash>/<hash> folder in the cache, or "" if there is none."""
    for hash1 in os.listdir(cache_root):
        hash1_path = os.path.join(cache_root, hash1)
        if not os.path.isdir(hash1_path):
            continue
        for hash2 in os.listdir(hash1_path):
            hash2_path = os.path.join(hash1_path, hash2)
            if os.path.isdir(hash2_path):
                return hash2_path
    return ""


def _report_cache_candidates(
    candidates: List[Tuple[str, str, bool]], cache_root: str
) -> None:
    """List, for --debug, the folders _find_terragrunt_cache_dir() weighs up."""
    if not candidates:
        return
    _tg_debug(
        f"\n[tg-debug] _find_terragrunt_cache_dir candidates ({len(candidates)}):"
    )
    for root, marker, sig in candidates:
        rel = os.path.relpath(root, cache_root)
        _tg_debug(f"  {rel}: marker={marker} terragrunt_sig_in_first_200B={sig}")


def _find_terragrunt_cache_dir(workdir: str, debug: bool = False) -> str:
    """Find the terraform working directory inside .terragrunt-cache.

    Terragrunt downloads sources into .terragrunt-cache/<hash>/<hash>/.
    For sources with a //subfolder (e.g., git::https://...//modules/vpc),
    terraform runs inside the subfolder, not the repo root.

    We locate the working directory by searching for Terragrunt-generated
    files (backend.tf or provider.tf with the Terragrunt signature).

    Args:
        workdir: The terragrunt module source directory.
        debug: If True, log every candidate considered and the final pick.

    Returns:
        Absolute path to the terraform working directory in cache.

    Raises:
        RuntimeError: If cache structure not found.
    """
    cache_root = os.path.join(workdir, ".terragrunt-cache")
    if not os.path.isdir(cache_root):
        raise RuntimeError(
            f"No .terragrunt-cache found in {workdir}. "
            "Ensure terragrunt init ran successfully."
        )
    # Search for Terragrunt-generated files to find the actual working dir.
    # These are placed in the directory where terraform runs, which may be
    # a subfolder for sources like git::https://...//modules/db_subnet_group.
    candidates = _generated_files(cache_root)
    if debug:
        _report_cache_candidates(candidates, cache_root)

    signed = [root for root, _, signature in candidates if signature]
    if signed:
        if debug:
            _tg_debug(f"[tg-debug] picked: {os.path.relpath(signed[0], cache_root)}")
        return signed[0]

    # Fallback: return the first hash2 directory
    fallback = _first_download_folder(cache_root)
    if not fallback:
        raise RuntimeError(
            f"No cache subdirectory found in {cache_root}. "
            "Ensure terragrunt init ran successfully."
        )
    if debug:
        _tg_debug(
            f"[tg-debug] no signature match; falling back to "
            f"{os.path.relpath(fallback, cache_root)}"
        )
    return fallback


def detect_terragrunt(source_path: str) -> dict:
    """Detect if a source directory is a Terragrunt project.

    Scans for terragrunt.hcl in the source directory and child directories.
    Skips .terragrunt-cache directories.

    Args:
        source_path: Absolute path to the source directory.

    Returns:
        Dict with keys: is_terragrunt, is_multi_module, child_modules.
    """
    result = {
        "is_terragrunt": False,
        "is_multi_module": False,
        "child_modules": [],
    }
    abs_source = os.path.abspath(source_path)
    # Check if source dir itself has terragrunt.hcl
    if os.path.isfile(os.path.join(abs_source, "terragrunt.hcl")):
        result["is_terragrunt"] = True

    # Scan child directories for terragrunt.hcl (recursive, skip cache dirs)
    child_modules = []
    for root, dirs, files in os.walk(abs_source):
        # Skip .terragrunt-cache directories
        dirs[:] = [d for d in dirs if d != ".terragrunt-cache"]
        # Skip the source dir itself (already checked)
        if os.path.abspath(root) == abs_source:
            continue
        if "terragrunt.hcl" in files:
            child_modules.append(os.path.abspath(root))

    if child_modules:
        result["is_terragrunt"] = True
        result["is_multi_module"] = True
        result["child_modules"] = sorted(child_modules)

    return result


def _parse_version(version_str: str) -> tuple:
    """Parse a version string into a comparable tuple."""
    parts = version_str.strip().split(".")
    return tuple(int(p) for p in parts[:3])


def check_terragrunt_version() -> str:
    """Check that terragrunt is installed and meets minimum version.

    Returns:
        Version string (e.g., "0.67.4").

    Raises:
        FileNotFoundError: If terragrunt binary is not in PATH.
        RuntimeError: If version is below minimum.
    """
    try:
        result = subprocess.run(
            ["terragrunt", "--version"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError:
        raise FileNotFoundError(
            "Terragrunt detected but 'terragrunt' command not found. "
            "Install from https://terragrunt.gruntwork.io/docs/getting-started/install/"
        )

    # Parse version from output like "terragrunt version v0.67.4"
    # Some installations report "terragrunt version latest" — treat as acceptable.
    output = result.stdout + result.stderr
    match = re.search(r"v?(\d+\.\d+\.\d+)", output)
    if not match:
        if "latest" in output.lower():
            return "latest"
        raise RuntimeError(
            f"Could not parse Terragrunt version from output: {output.strip()}"
        )

    version = match.group(1)
    if _parse_version(version) < _parse_version(MIN_TERRAGRUNT_VERSION):
        raise RuntimeError(
            f"Terragrunt version {version} is not supported. "
            f"Please upgrade to v{MIN_TERRAGRUNT_VERSION} or later."
        )

    return version


def _load_terragrunt_hcl(module_path: str, skipped: str) -> Dict[str, Any]:
    """Parse a module's terragrunt.hcl; {} when it is missing or unreadable.

    Args:
        module_path: Directory containing terragrunt.hcl
        skipped: What is left out when it cannot be parsed, for the warning
    """
    hcl_path = os.path.join(module_path, "terragrunt.hcl")
    if not os.path.isfile(hcl_path):
        return {}
    try:
        with open(hcl_path) as f:
            return helpers.load_hcl(f)
    except Exception as e:
        # python-hcl2 may not support every Terragrunt construct; warn so the
        # user knows what was skipped for this module
        click.echo(
            click.style(
                f"WARNING: Could not parse {hcl_path} ({e}); "
                f"{skipped} for this module will be skipped",
                fg="yellow",
            )
        )
        return {}


def _dependency_blocks(parsed: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """Name and content of each dependency "name" { ... } block."""
    return [
        (name, config)
        for block in parsed.get("dependency", [])
        if isinstance(block, dict)
        for name, config in block.items()
        if isinstance(config, dict)
    ]


def _scan_dependency_dirs(module_path: str) -> List[str]:
    """Scan a terragrunt.hcl file for dependency blocks and return their absolute paths.

    When running single-module mode, Terragrunt auto-inits dependency modules
    to read their outputs. These dependency modules also need the backend
    override, otherwise their init will try to configure the real backend.

    Args:
        module_path: Absolute path to directory containing terragrunt.hcl.

    Returns:
        List of absolute paths to dependency module directories.
    """
    parsed = _load_terragrunt_hcl(module_path, "dependency overrides")
    dep_dirs = []
    for _, dep_config in _dependency_blocks(parsed):
        config_path = dep_config.get("config_path", "")
        if not config_path:
            continue
        abs_path = os.path.normpath(os.path.join(module_path, config_path))
        if os.path.isdir(abs_path):
            dep_dirs.append(abs_path)
    return dep_dirs


def _prepare_tg_source(source: str) -> Tuple[str, List[str]]:
    """Prepare a Terragrunt source directory for plan execution.

    Writes terravision_override.tf to the source directory AND to any
    dependency module directories discovered from the terragrunt.hcl.
    This ensures that when Terragrunt auto-inits dependency modules,
    they also use the local backend override.

    Terragrunt copies .tf files from the module directory into
    .terragrunt-cache before running Terraform, so the override reaches
    Terraform via the standard _override.tf naming convention.

    Args:
        source: Path to the source directory.

    Returns:
        Tuple of (codepath, list of override file paths to clean up).
    """
    codepath = os.path.abspath(source)
    override_path = os.path.join(codepath, "terravision_override.tf")
    if os.path.exists(override_path):
        # Already written by tg_run_all_plan — don't double-write or double-clean
        return codepath, []

    override_files = []
    # Write override to the main module directory
    override_files.append(tfwrapper._write_override(codepath))

    # Write override to all dependency module directories so that
    # Terragrunt's auto-init of dependencies also uses local backend
    for dep_dir in _scan_dependency_dirs(codepath):
        dep_override = os.path.join(dep_dir, "terravision_override.tf")
        if not os.path.exists(dep_override):
            override_files.append(tfwrapper._write_override(dep_dir))

    return codepath, override_files


def _sync_local_state_into_cache(cache_dir: str, debug: bool) -> None:
    """Sync the local-backend state from TF_DATA_DIR into the cache directory.

    Issue #114: After terragrunt's first init configures the real backend
    (e.g. s3), `cache_dir/.terraform/terraform.tfstate` records
    backend.type='s3'. Our fallback `terraform init -reconfigure` then
    writes a local-backend state, but it lands in TF_DATA_DIR (the temp
    dir terravision exports), not in the cache dir.

    The user reporting #114 (terragrunt 0.94+) hits this: stored state in
    cache_dir says s3, merged config (backend.tf + override) says local,
    and `terragrunt plan` reads from cache_dir/.terraform rather than the
    inherited TF_DATA_DIR — producing "Backend type changed from local to
    s3" mid-plan. Sync the freshly-written local state INTO the cache so
    both locations agree on backend.type='local' regardless of which path
    terragrunt's plan invocation actually consults.
    """
    tf_data_dir = os.environ.get("TF_DATA_DIR", "")
    if not tf_data_dir:
        return
    src_state = os.path.join(tf_data_dir, "terraform.tfstate")
    if not os.path.exists(src_state):
        return

    dst_dir = os.path.join(cache_dir, ".terraform")
    os.makedirs(dst_dir, exist_ok=True)
    dst_state = os.path.join(dst_dir, "terraform.tfstate")
    try:
        with open(src_state) as src, open(dst_state, "w") as dst:
            dst.write(src.read())
    except OSError as e:
        if debug:
            click.echo(
                click.style(
                    f"[tg-debug] could not sync state {src_state} -> {dst_state}: {e}",
                    fg="magenta",
                )
            )


def _run_terragrunt_init(workdir: str, debug: bool) -> str:
    """Run terragrunt init and ensure the local backend override is in the cache.

    The override file must be written to the source directory (and any
    dependency module directories) BEFORE calling this function.
    Terragrunt copies .tf files from the module directory into
    .terragrunt-cache, so the override reaches Terraform via the
    standard _override.tf naming convention.

    After init, writes the override to the cache directory as a safety
    net (in case Terragrunt didn't copy it), then re-runs `terraform
    init -reconfigure` in the cache so the backend state is consistent
    with the override (issue #114).

    Returns:
        Absolute path to the terraform working directory in cache.
    """
    click.echo(click.style("\nRunning Terragrunt Init..\n", fg="white", bold=True))
    init_cmd = ["terragrunt", "init", "-reconfigure"]
    result = subprocess.run(
        init_cmd,
        capture_output=not debug,
        text=True,
        cwd=workdir,
        env=_tg_env(),
        stdin=subprocess.DEVNULL,
    )

    # Try to find the cache directory (should exist if source download succeeded)
    try:
        cache_dir = _find_terragrunt_cache_dir(workdir, debug=debug)
    except RuntimeError:
        if result.returncode != 0:
            stderr = result.stderr or ""
            hint = _get_init_error_hint(stderr)
            raise RuntimeError(f"Terragrunt init failed:\n{stderr}{hint}")
        raise

    _tg_debug_snapshot("after terragrunt init", cache_dir, debug)

    # Safety net: ensure override is in the cache directory. Terragrunt
    # downloads remote sources directly into the cache, so an override
    # written to the user's source dir never reaches it.
    cache_override = os.path.join(cache_dir, "terravision_override.tf")
    if not os.path.exists(cache_override):
        tfwrapper._write_override(cache_dir)

    # Run terraform init in the cache regardless of whether terragrunt's
    # init succeeded. Issue #114: even when terragrunt init returns 0,
    # the cache's stored backend state can still claim the user's real
    # backend (e.g. s3) because terragrunt's auto-init ran before our
    # override reached the cache. A fresh `-reconfigure` reinitialises
    # the stored state to match the override (local).
    tf_result = subprocess.run(
        [helpers.get_tf_binary(), "init", "-reconfigure", "-input=false"],
        capture_output=not debug,
        text=True,
        cwd=cache_dir,
        stdin=subprocess.DEVNULL,
    )
    if tf_result.returncode != 0:
        stderr = (result.stderr or "") + (tf_result.stderr or "")
        hint = _get_init_error_hint(stderr)
        raise RuntimeError(f"Terragrunt init failed:\n{stderr}{hint}")

    # Sync the local-backend state into the cache so terragrunt plan
    # reads the same backend.type from both TF_DATA_DIR and cache_dir
    # (issue #114).
    _sync_local_state_into_cache(cache_dir, debug)

    _tg_debug_snapshot("after fallback terraform init", cache_dir, debug)

    return cache_dir


def _get_init_error_hint(stderr: str) -> str:
    """Return a user-friendly hint based on init error content."""
    if "find_in_parent_folders" in stderr:
        return (
            "\nHint: Terragrunt uses find_in_parent_folders() to locate config "
            "files (e.g., root.hcl, account.hcl) in parent directories. "
            "Make sure --source points to a path where parent directories "
            "are accessible. If using Docker, mount the entire infrastructure "
            "repo root (not just a subdirectory) so that parent HCL files "
            "are reachable."
        )
    elif "Could not download module" in stderr or "Module not found" in stderr:
        return "\nHint: Check that the module source URL is accessible and credentials are configured."
    elif "error downloading" in stderr or "unable to fork" in stderr:
        return (
            "\nHint: Failed to download a module source. If using Docker, "
            "ensure SSH keys and git are available inside the container "
            "(e.g., mount ~/.ssh). For HTTPS sources, ensure credentials "
            "are configured."
        )
    elif ".terragrunt-cache" in stderr:
        return "\nHint: Try clearing the cache with: rm -rf .terragrunt-cache"
    return ""


def _run_terragrunt_plan(
    workdir: str,
    varfiles: list,
    tfplan_path: str,
    debug: bool,
    cache_dir: str = "",
) -> None:
    """Run terragrunt plan with -refresh=false.

    Uses terragrunt (not terraform directly) so that dependency inputs
    are resolved from mock_outputs and passed as terraform variables.

    cache_dir is optional and only used for diagnostic snapshots when
    debug=True (issue #114 investigation).
    """
    _tg_debug_snapshot("before terragrunt plan", cache_dir, debug)
    click.echo(click.style("\nGenerating Terragrunt Plan..\n", fg="white", bold=True))
    plan_cmd = ["terragrunt", "plan", "-refresh=false", "-input=false"]
    for vf in varfiles:
        plan_cmd.extend(["-var-file", vf])
    plan_cmd.extend(["-out", tfplan_path])
    result = subprocess.run(
        plan_cmd,
        capture_output=not debug,
        text=True,
        cwd=workdir,
        env=_tg_env(),
        stdin=subprocess.DEVNULL,
    )
    _tg_debug_snapshot("after terragrunt plan", cache_dir, debug)
    if result.returncode != 0:
        stderr = result.stderr or ""
        hint = ""
        if "mock_outputs" in stderr or "dependency" in stderr.lower():
            hint = (
                "\nHint: If this module has dependencies on undeployed modules, "
                "ensure mock_outputs are configured in the dependency blocks."
            )
        raise RuntimeError(f"Terragrunt plan failed:\n{stderr}{hint}")


def _decode_tg_plan(
    workdir: str,
    tfplan_path: str,
    tfplan_json_path: str,
    tfgraph_path: str,
    debug: bool,
) -> Tuple[dict, dict]:
    """Decode terragrunt plan and graph output into JSON.

    Runs terraform show -json and terraform graph directly in the
    .terragrunt-cache directory.  We avoid running these via terragrunt
    because Terragrunt's auto-init can re-process the cache (re-download
    source, re-run generate blocks) which disrupts the backend state
    between the plan and decode phases.

    Returns:
        Tuple of (plan_data, graph_data).
    """
    cache_dir = _find_terragrunt_cache_dir(workdir)

    # Generate plan JSON via terraform show directly in cache
    with open(tfplan_json_path, "w") as f:
        result = subprocess.run(
            [helpers.get_tf_binary(), "show", "-json", tfplan_path],
            stdout=f,
            stderr=None if debug else subprocess.PIPE,
            text=True,
            cwd=cache_dir,
            stdin=subprocess.DEVNULL,
        )
    if result.returncode != 0:
        raise RuntimeError(
            f"{helpers.get_tf_binary().title()} show failed:\n{result.stderr or ''}"
        )

    with open(tfplan_json_path) as f:
        plan_data = json.load(f)

    # Generate graph DOT
    with open(tfgraph_path, "w") as f:
        result = subprocess.run(
            [helpers.get_tf_binary(), "graph"],
            stdout=f,
            stderr=None if debug else subprocess.PIPE,
            text=True,
            cwd=cache_dir,
            stdin=subprocess.DEVNULL,
        )
    if result.returncode != 0:
        raise RuntimeError(
            f"{helpers.get_tf_binary().title()} graph failed:\n{result.stderr or ''}"
        )

    # Convert DOT to JSON
    graph_data = tfwrapper.convert_dot_to_json(tfgraph_path)

    return plan_data, graph_data


def tg_initplan(
    source: str,
    varfile: list,
    workspace: str,
    debug: bool,
    upgrade: bool,
) -> dict:
    """Execute terragrunt init, plan, show, and graph for a single module.

    Returns tfdata dict in the same format as tfwrapper.tf_initplan().
    Note: generate blocks (backend.tf, provider.tf) are handled automatically
    by the Terragrunt CLI delegation.
    """
    check_terragrunt_version()
    codepath, override_files = _prepare_tg_source(source)

    # Write plan artifacts into the per-process temp dir (not the shared
    # /tmp root) so concurrent terravision runs don't clobber each other.
    tfplan_path = os.path.join(tfwrapper.temp_dir.name, "tg_tfplan.bin")
    tfplan_json_path = os.path.join(tfwrapper.temp_dir.name, "tg_tfplan.json")
    tfgraph_path = os.path.join(tfwrapper.temp_dir.name, "tg_tfgraph.dot")

    try:
        cache_dir = _run_terragrunt_init(codepath, debug)
        _run_terragrunt_plan(codepath, varfile, tfplan_path, debug, cache_dir=cache_dir)
        plan_data, graph_data = _decode_tg_plan(
            codepath, tfplan_path, tfplan_json_path, tfgraph_path, debug
        )
    finally:
        for f in override_files:
            tfwrapper._cleanup_override(f)
        # Also clean up override from cache dir
        cache_override = None
        try:
            cd = _find_terragrunt_cache_dir(codepath)
            cache_override = os.path.join(cd, "terravision_override.tf")
        except RuntimeError:
            pass
        tfwrapper._cleanup_override(cache_override)

    # Build tfdata matching tf_initplan output format
    # Use cache_dir as codepath so read_tfsource() finds .tf files
    tfdata = {
        "codepath": cache_dir,
        "workdir": str(Path.cwd()),
        "terraform_init_dir": os.environ.get("TF_DATA_DIR", ""),
        "plandata": plan_data,
        "tf_resources_created": plan_data.get("resource_changes", []),
        "tfgraph": graph_data,
        "graphdict": {},
        "meta_data": {},
        "node_list": [],
        "annotations": {},
        "all_output": {},
        "hidden": [],
        "is_terragrunt": True,
    }

    return tfdata


def _discover_child_modules(source: str) -> List[str]:
    """Discover child directories containing terragrunt.hcl.

    Walks the source directory recursively, skipping .terragrunt-cache.

    Args:
        source: Root directory to scan.

    Returns:
        List of absolute paths to child module directories.
    """
    result = detect_terragrunt(source)
    return result["child_modules"]


def _module_name_from_path(source_root: str, module_path: str) -> str:
    """Derive a module name from relative path, replacing separators with underscores."""
    rel = os.path.relpath(module_path, source_root)
    return rel.replace(os.sep, "_").replace("/", "_")


def _inputs_block(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """The inputs of a parsed terragrunt.hcl, which may come as a list."""
    inputs = parsed.get("inputs", {})
    if isinstance(inputs, list):
        inputs = inputs[0] if inputs else {}
    return inputs if isinstance(inputs, dict) else {}


def _parse_tg_dependencies(module_path: str) -> dict:
    """Parse dependency blocks and inputs from a terragrunt.hcl file.

    Uses python-hcl2 to parse the HCL. Extracts dependency blocks and
    inputs that reference dependency.<name>.outputs.<key>.

    Args:
        module_path: Absolute path to directory containing terragrunt.hcl.

    Returns:
        Dict with keys:
          - "dependencies": {dep_name: config_path}
          - "dep_inputs": {input_key: {"dep_name": str, "output_key": str}}
    """
    result = {"dependencies": {}, "dep_inputs": {}}
    parsed = _load_terragrunt_hcl(module_path, "cross-module dependency links")

    # Extract dependency blocks: dependency "name" { config_path = "..." }
    for dep_name, dep_config in _dependency_blocks(parsed):
        config_path = dep_config.get("config_path", "")
        result["dependencies"][dep_name] = os.path.normpath(
            os.path.join(module_path, config_path)
        )

    # Extract inputs block and find dependency references
    dep_ref_pattern = re.compile(r"dependency\.(\w+)\.outputs\.(\w+)")
    for input_key, input_value in _inputs_block(parsed).items():
        match = dep_ref_pattern.search(str(input_value))
        if match:
            result["dep_inputs"][input_key] = {
                "dep_name": match.group(1),
                "output_key": match.group(2),
            }

    return result


def _find_resource_by_type_hint(resource_changes: list, type_hint: str) -> str:
    """Find a resource address whose type matches an output key name hint.

    E.g., type_hint="vpc_id" -> look for resources starting with "aws_vpc",
    "google_compute_network", "azurerm_virtual_network".
    """
    # Build candidate type prefixes from the hint
    # vpc_id -> vpc, subnet_ids -> subnet, security_group_id -> security_group
    hint = re.sub(r"_?ids?$", "", type_hint)  # strip trailing _id/_ids

    for rc in resource_changes:
        if rc.get("mode") != "managed":
            continue
        rtype = rc.get("type", "")
        # Check if resource type contains the hint (e.g., "aws_vpc" contains "vpc")
        type_suffix = rtype.split("_", 1)[-1] if "_" in rtype else rtype
        if hint and hint in type_suffix:
            return rc.get("address", "")

    # Fallback: return first managed resource
    for rc in resource_changes:
        if rc.get("mode") == "managed":
            return rc.get("address", "")

    return ""


def _producer_resource(
    dep_info: Dict[str, str],
    dependencies: Dict[str, str],
    per_module_resources: Dict[str, list],
    source_root: str,
) -> str:
    """Address of the resource an input takes from another module, or ""."""
    # Find the producer module's config path and its module name
    producer_path = dependencies.get(dep_info["dep_name"], "")
    if not producer_path:
        return ""
    producer_name = _module_name_from_path(source_root, producer_path)
    # Resource addresses in per_module_resources are already prefixed
    # with module.<name>. from the plan merging step
    # (e.g., "module.vpc.aws_subnet.public")
    return _find_resource_by_type_hint(
        per_module_resources.get(producer_name, []), dep_info["output_key"]
    )


def _inject_dependency_refs(
    merged_tfdata: dict,
    per_module_deps: Dict[str, dict],
    per_module_resources: Dict[str, list],
    source_root: str,
) -> dict:
    """Inject cross-module edges into graphdict based on dependency blocks.

    For each consumer module's dependency, finds the matching producer resource
    and adds a direct edge in graphdict from consumer resources to the producer
    resource. This is more reliable than metadata injection because terraform
    plan already resolves variables to their final values (mock values), so
    there's no variable reference left in metadata to replace.
    """
    graphdict = merged_tfdata.get("graphdict", {})
    for consumer_name, deps in per_module_deps.items():
        consumer_nodes = [
            n for n in graphdict if n.startswith(f"module.{consumer_name}.")
        ]
        for dep_info in deps.get("dep_inputs", {}).values():
            producer = _producer_resource(
                dep_info, deps["dependencies"], per_module_resources, source_root
            )
            if not producer:
                continue
            # Add edges from consumer resources to producer resource in graphdict
            for node in consumer_nodes:
                if producer not in graphdict[node]:
                    graphdict[node].append(producer)

    return merged_tfdata


def tg_run_all_plan(
    source: str,
    varfile: list,
    workspace: str,
    debug: bool,
    upgrade: bool,
) -> dict:
    """Execute terragrunt plan for all child modules and merge results.

    Discovers child modules, runs tg_initplan() on each, merges plans
    with module.<relative_path>. prefixes, parses dependency blocks, and
    injects cross-module references into metadata.

    Returns unified tfdata dict.
    """
    check_terragrunt_version()
    source_root = os.path.abspath(source)
    child_modules = _discover_child_modules(source_root)

    if not child_modules:
        raise RuntimeError(
            f"No child modules found in {source_root}. "
            "Expected directories containing terragrunt.hcl."
        )

    # Write override files to ALL child modules before running any plans.
    # This ensures dependency resolution (terragrunt auto-inits dependency
    # modules to read outputs) also picks up the local backend override.
    # This covers both child modules within the source AND any external
    # dependencies they reference.
    override_files = []
    all_module_dirs = set(child_modules)
    for module_path in child_modules:
        # Also discover dependencies that might be outside the child modules
        for dep_dir in _scan_dependency_dirs(module_path):
            all_module_dirs.add(dep_dir)

    for module_dir in all_module_dirs:
        override_path = os.path.join(module_dir, "terravision_override.tf")
        if not os.path.exists(override_path):
            override_dest = tfwrapper._write_override(module_dir)
            override_files.append(override_dest)

    try:
        return _run_all_modules(
            source_root, child_modules, varfile, workspace, debug, upgrade
        )
    finally:
        for f in override_files:
            tfwrapper._cleanup_override(f)


def _run_all_modules(
    source_root: str,
    child_modules: List[str],
    varfile: list,
    workspace: str,
    debug: bool,
    upgrade: bool,
) -> dict:
    """Run plans for all child modules and merge results."""
    # Collect per-module plans
    per_module_results = {}
    per_module_resources = {}
    all_resource_changes = []
    cache_dirs = []

    for module_path in child_modules:
        mod_name = _module_name_from_path(source_root, module_path)
        click.echo(
            click.style(
                f"\nProcessing Terragrunt module: {mod_name}\n",
                fg="cyan",
            )
        )
        mod_tfdata = tg_initplan(module_path, varfile, workspace, debug, upgrade)
        per_module_results[mod_name] = mod_tfdata
        per_module_resources[mod_name] = mod_tfdata.get("tf_resources_created", [])
        cache_dirs.append(mod_tfdata["codepath"])

        # Prefix resource addresses with module.<name>.
        for rc in mod_tfdata.get("tf_resources_created", []):
            original_addr = rc.get("address", "")
            rc["address"] = f"module.{mod_name}.{original_addr}"
            if "module_address" in rc:
                rc["module_address"] = f"module.{mod_name}.{rc['module_address']}"
            else:
                rc["module_address"] = f"module.{mod_name}"
            all_resource_changes.append(rc)

    # Merge into unified tfdata
    # codepath is a list of cache directories so read_tfsource() finds .tf files
    merged_tfdata = {
        "codepath": cache_dirs if cache_dirs else source_root,
        "workdir": str(Path.cwd()),
        "terraform_init_dir": os.environ.get("TF_DATA_DIR", ""),
        "plandata": {"resource_changes": all_resource_changes},
        "tf_resources_created": all_resource_changes,
        "tfgraph": _merge_graphs(per_module_results, source_root),
        "graphdict": {},
        "meta_data": {},
        "node_list": [],
        "annotations": {},
        "all_output": {},
        "hidden": [],
        "is_terragrunt": True,
    }

    # Parse dependencies from each child's terragrunt.hcl
    per_module_deps = {}
    for module_path in child_modules:
        mod_name = _module_name_from_path(source_root, module_path)
        try:
            deps = _parse_tg_dependencies(module_path)
            per_module_deps[mod_name] = deps
        except Exception as e:
            click.echo(
                click.style(
                    f"Warning: Could not parse dependencies for {mod_name}: {e}",
                    fg="yellow",
                )
            )

    # Inject cross-module references (done after setup_tfdata populates meta_data)
    merged_tfdata["_tg_dependency_info"] = {
        "per_module_deps": per_module_deps,
        "per_module_resources": per_module_resources,
        "source_root": source_root,
    }

    return merged_tfdata


def _merge_graphs(per_module_results: Dict[str, dict], source_root: str) -> dict:
    """Merge per-module DOT graphs into one combined graph.

    Prefixes node IDs with module.<name>. and concatenates all edges.
    Returns a merged graph data dict.
    """
    merged = {"name": "merged", "objects": [], "edges": []}

    for mod_name, mod_tfdata in per_module_results.items():
        graph = mod_tfdata.get("tfgraph", {})
        if not graph:
            continue

        # Remap node IDs with offset to avoid collisions
        id_offset = len(merged["objects"])

        for obj in graph.get("objects", []):
            new_obj = dict(obj)
            new_obj["_gvid"] = obj.get("_gvid", 0) + id_offset
            # Prefix the node name
            name = obj.get("name", "")
            new_obj["name"] = f"module.{mod_name}.{name}"
            merged["objects"].append(new_obj)

        for edge in graph.get("edges", []):
            new_edge = dict(edge)
            new_edge["tail"] = edge.get("tail", 0) + id_offset
            new_edge["head"] = edge.get("head", 0) + id_offset
            merged["edges"].append(new_edge)

    return merged
