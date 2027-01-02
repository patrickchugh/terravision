"""Git library module for TerraVision.

This module handles cloning and caching of Terraform modules from various sources
including Git repositories (GitHub, GitLab, Bitbucket), Terraform Registry, and
Terraform Enterprise. Supports SSH, HTTPS, and registry URL formats.
"""

import operator
import os
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import threading
import zipfile
from pathlib import Path
from sys import exit
from typing import Dict, List, NoReturn, Set, Tuple, Any, Optional
from urllib.parse import unquote, urlparse

import click
import requests
from tqdm import tqdm

import modules.helpers as helpers

# GitPython looks for git when it is imported and, by default, raises if it
# is missing, which took down the whole MCP server in apps that start it
# with a bare PATH (Claude Desktop on Windows). Find a standard install
# first, and never fail at import: the dependency checks report a missing
# Git with the command to install it.
helpers.restore_tool_paths()
os.environ.setdefault("GIT_PYTHON_REFRESH", "quiet")
import git  # noqa: E402
from git import RemoteProgress  # noqa: E402

from modules.helpers import *  # noqa: E402


def _parse_version(version_str: str) -> Optional[Tuple[int, ...]]:
    """Parse a version string like '5.48.0' into a tuple of ints.

    Returns None for unparseable versions (e.g., pre-release '1.0.0-pre').
    """
    try:
        return tuple(int(x) for x in version_str.split("."))
    except ValueError:
        return None


# How a version must compare with the one a constraint names. Longer symbols
# come first, so ">=" is not read as ">".
_COMPARISONS = (
    ("!=", operator.ne),
    (">=", operator.ge),
    ("<=", operator.le),
    (">", operator.gt),
    ("<", operator.lt),
    ("=", operator.eq),
)


def _is_compatible(version: Tuple[int, ...], bound: str) -> bool:
    """Whether a version satisfies ``~> bound``.

    ~> X.Y means >= X.Y, < (X+1).0
    ~> X.Y.Z means >= X.Y.Z, < X.(Y+1).0
    """
    min_ver = _parse_version(bound)
    if min_ver is None:
        return False
    if len(min_ver) <= 2:
        max_ver = (min_ver[0] + 1, 0, 0)
    else:
        max_ver = (min_ver[0], min_ver[1] + 1, 0)
    return min_ver <= version < max_ver


def _satisfies(version: Tuple[int, ...], constraint: str) -> bool:
    """Whether a version satisfies one constraint, such as ">= 5.0"."""
    if constraint.startswith("~>"):
        return _is_compatible(version, constraint[2:].strip())
    # Without an operator it is a bare version string
    compare, bound_text = operator.eq, constraint
    for symbol, comparison in _COMPARISONS:
        if constraint.startswith(symbol):
            compare, bound_text = comparison, constraint[len(symbol) :].strip()
            break
    bound = _parse_version(bound_text)
    return bound is not None and compare(version, bound)


def _resolve_version_constraint(constraint: str, versions: List[str]) -> Optional[str]:
    """Resolve a Terraform version constraint against available versions.

    Supports ~>, >=, <=, >, <, =, != operators and comma-separated constraints.
    Returns the latest version satisfying all constraints, or None.
    """
    constraint = constraint.strip()
    if not constraint or not versions:
        return None

    # Parse individual constraints from comma-separated string
    constraints = [c.strip() for c in constraint.split(",")]
    matching = []
    for candidate in versions:
        version = _parse_version(candidate)
        if version is not None and all(_satisfies(version, c) for c in constraints):
            matching.append(candidate)
    if not matching:
        return None
    matching.sort(key=_parse_version)
    return matching[-1]


# Global module-level variables
all_repos: List[str] = list()
annotations: Dict[str, Any] = dict()
abspath: str = os.path.abspath(__file__)
dname: str = os.path.dirname(abspath)
MODULE_DIR: str = str(Path(Path.home(), ".terravision", "module_cache"))

# Create module cache directory if it doesn't exist
os.makedirs(MODULE_DIR, exist_ok=True)


class CloneProgress(RemoteProgress):
    """Progress bar for git clone operations.

    Displays a progress bar using tqdm during git repository cloning.
    """

    def __init__(self) -> None:
        """Initialize progress bar."""
        super().__init__()
        self.pbar = tqdm(leave=False)

    def update(
        self,
        op_code: int,
        cur_count: int,
        max_count: Optional[int] = None,
        message: str = "",
    ) -> None:
        """Update progress bar with current clone status.

        Args:
            op_code: Git operation code
            cur_count: Current progress count
            max_count: Maximum progress count
            message: Optional status message
        """
        self.pbar.total = max_count
        self.pbar.n = cur_count
        self.pbar.refresh()


# Known git hosting domains that should be cloned directly (not via registry API)
GIT_HOSTING_DOMAINS = ["github.com", "gitlab.com", "bitbucket.org"]

# Archive file extensions supported for HTTP module sources
ARCHIVE_EXTENSIONS = (
    ".zip",
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
    ".tar",
)


def _is_http_archive(url: str) -> bool:
    """Check if a URL points to a downloadable archive file.

    Args:
        url: URL to check (may have s3::, gcs::, or query parameters)

    Returns:
        True if URL ends with a known archive extension
    """
    # Strip s3::/gcs:: prefixes and query parameters for extension check
    clean = url
    for prefix in ("s3::", "gcs::"):
        if clean.startswith(prefix):
            clean = clean[len(prefix) :]
    # Remove query params first, then strip // subfolder (keep archive path, not subfolder)
    clean = clean.split("?")[0]
    # For protocol URLs, skip protocol //, then strip // subfolder
    if clean.startswith(("https://", "http://")):
        protocol_end = clean.find("//") + 2
        remaining = clean[protocol_end:]
        if "//" in remaining:
            clean = clean[:protocol_end] + remaining.split("//", 1)[0]
    return any(clean.endswith(ext) for ext in ARCHIVE_EXTENSIONS)


# Limits for a downloaded module archive. Terraform modules are small; these
# stop a crafted archive (an "archive bomb") from filling the disk.
_ARCHIVE_MAX_ENTRIES = 10_000
_ARCHIVE_MAX_BYTES = 1024**3  # 1 GiB uncompressed


def _check_archive_members(members: List[Tuple[str, int]], destination: str) -> None:
    """Refuse an archive that is too large or writes outside its destination.

    Args:
        members: (path, uncompressed size) of each archive entry
        destination: Directory the archive will be extracted into

    Raises:
        ValueError: If the archive has too many entries, expands past the
            size limit, or has a path that leaves the destination
    """
    if len(members) > _ARCHIVE_MAX_ENTRIES:
        raise ValueError(
            f"archive has {len(members)} entries, more than {_ARCHIVE_MAX_ENTRIES}"
        )
    total = sum(size for _, size in members)
    if total > _ARCHIVE_MAX_BYTES:
        raise ValueError(
            f"archive expands to {total} bytes, more than {_ARCHIVE_MAX_BYTES}"
        )
    root = os.path.realpath(destination)
    for name, _ in members:
        target = os.path.realpath(os.path.join(root, name))
        if os.path.commonpath([root, target]) != root:
            raise ValueError(f"archive entry {name!r} is outside the destination")


def _download_and_extract_archive(url: str, destination: str) -> None:
    """Download an archive from HTTP URL and extract it to destination.

    Supports .zip, .tar.gz, .tgz, .tar.bz2, .tbz2, .tar.xz, .txz, and .tar.
    Handles s3:: and gcs:: prefixed URLs by stripping the prefix.

    Args:
        url: HTTP URL to download the archive from
        destination: Local directory to extract archive contents into
    """
    # Strip s3::/gcs:: prefixes — the underlying URL is plain HTTP
    for prefix in ("s3::", "gcs::"):
        if url.startswith(prefix):
            url = url[len(prefix) :]

    # Remove ?ref= or other query params from download URL
    download_url = url.split("?")[0]

    click.echo(f"  Downloading archive: {download_url}")

    try:
        resp = requests.get(download_url, stream=True, timeout=120)
        resp.raise_for_status()
    except Exception as e:
        click.echo(
            click.style(
                f"\nERROR: Failed to download archive from {download_url}: {e}",
                fg="red",
                bold=True,
            )
        )
        exit(1)

    # Write to a temp file, then extract
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        for chunk in resp.iter_content(chunk_size=8192):
            tmp.write(chunk)
        tmp_path = tmp.name

    try:
        os.makedirs(destination, exist_ok=True)

        if download_url.endswith(".zip"):
            with zipfile.ZipFile(tmp_path, "r") as zf:
                _check_archive_members(
                    [(info.filename, info.file_size) for info in zf.infolist()],
                    destination,
                )
                # Every member was checked above
                zf.extractall(destination)  # noqa: S202  # nosec B202
        elif any(
            download_url.endswith(ext)
            for ext in (
                ".tar.gz",
                ".tgz",
                ".tar.bz2",
                ".tbz2",
                ".tar.xz",
                ".txz",
                ".tar",
            )
        ):
            # The "data" filter blocks links out of the destination, device
            # files and absolute paths. Python 3.11.4 and later have it;
            # extracting without it is unsafe, so older versions stop here.
            if not hasattr(tarfile, "data_filter"):
                click.echo(
                    click.style(
                        "\nERROR: Extracting a .tar module archive safely needs "
                        "Python 3.11.4 or later.",
                        fg="red",
                        bold=True,
                    )
                )
                exit(1)
            with tarfile.open(tmp_path, "r:*") as tf:
                _check_archive_members(
                    [(member.name, member.size) for member in tf.getmembers()],
                    destination,
                )
                tf.extractall(destination, filter="data")
        else:
            click.echo(
                click.style(
                    f"\nERROR: Unsupported archive format: {download_url}",
                    fg="red",
                    bold=True,
                )
            )
            exit(1)

        click.echo(click.style(f"  Extracted archive to {destination}", fg="green"))
    except (ValueError, tarfile.TarError, zipfile.BadZipFile) as e:
        click.echo(
            click.style(
                f"\nERROR: Refusing to extract archive from {download_url}: {e}",
                fg="red",
                bold=True,
            )
        )
        exit(1)
    finally:
        os.unlink(tmp_path)


def _is_git_hosting_url(sourceURL: str) -> bool:
    """Check if URL is for a known git hosting service.

    Args:
        sourceURL: Source URL to check

    Returns:
        True if URL contains a known git hosting domain
    """
    return any(domain in sourceURL for domain in GIT_HOSTING_DOMAINS)


def _extract_registry_versions(payload: Dict[str, Any]) -> List[str]:
    """Extract version strings from registry API responses.

    Supports both the public registry shape and Artifactory's Terraform
    registry shape returned from the /versions endpoint.
    """
    versions = payload.get("versions", [])
    if versions:
        if isinstance(versions[0], str):
            return versions
        return [item.get("version", "") for item in versions if item.get("version")]

    modules = payload.get("modules", [])
    if modules:
        module_versions = modules[0].get("versions", [])
        return [
            item.get("version", "")
            for item in module_versions
            if isinstance(item, dict) and item.get("version")
        ]

    return []


def _select_registry_version(
    version_constraint: str, available_versions: List[str]
) -> Optional[str]:
    """Pick the best matching registry version.

    When no constraint is provided, returns the latest parseable version.
    """
    if not available_versions:
        return None

    if version_constraint:
        return _resolve_version_constraint(version_constraint, available_versions)

    parseable_versions = [
        v for v in available_versions if _parse_version(v) is not None
    ]
    if not parseable_versions:
        return None
    parseable_versions.sort(key=_parse_version)
    return parseable_versions[-1]


def _resolve_registry_download_url(
    domain: str, gitaddress: str, resolved_version: str, headers: Dict[str, str]
) -> Optional[str]:
    """Resolve a Terraform registry download URL.

    Supports Artifactory's Terraform registry protocol, which returns the real
    archive URL via X-Terraform-Get on the /<version>/download endpoint.
    """
    download_endpoint = f"{domain}{gitaddress}/{resolved_version}/download"

    try:
        response = requests.head(
            download_endpoint,
            headers=headers,
            allow_redirects=False,
            timeout=10,
        )
    except requests.RequestException:
        response = requests.get(
            download_endpoint,
            headers=headers,
            allow_redirects=False,
            timeout=10,
        )

    terraform_get = response.headers.get("X-Terraform-Get")
    if terraform_get:
        return terraform_get

    location = response.headers.get("Location")
    if location:
        return location

    try:
        payload = response.json()
    except ValueError:
        return None

    for key in ("download_url", "download"):
        download_url = payload.get(key)
        if download_url:
            return download_url

    return None


def _is_registry_source(sourceURL: str) -> bool:
    """Whether a source names a registry module, not a repository or archive."""
    return not (
        _is_http_archive(sourceURL)
        or "git::" in sourceURL
        or sourceURL.startswith("git@git")
        or (helpers.check_for_domain(sourceURL) and _is_git_hosting_url(sourceURL))
    )


def get_clone_url(sourceURL: str, version_constraint: str = "") -> Tuple[str, str, str]:
    """Parse source URL and extract git clone URL, subfolder, and tag.

    Determines URL type and delegates to appropriate handler function.
    Supports git::, direct domain URLs, and Terraform Registry URLs.

    Args:
        sourceURL: Source URL in various formats (git::, registry, or direct URL)
        version_constraint: Terraform version constraint (e.g., "~> 5.0")

    Returns:
        Tuple of (git_url, subfolder, git_tag)
    """
    # Check for HTTP archive sources (e.g., .tgz, .zip from S3, GCS, or any HTTP URL)
    # Must check before git:: prefix since s3::/gcs:: could be confused with git::
    if _is_http_archive(sourceURL):
        return _handle_http_archive_url(sourceURL)

    # Check for git:: prefix (SSH or HTTPS git URLs)
    is_git_prefix = (
        sourceURL.startswith("git::ssh://")
        or sourceURL.startswith("git@git")
        or "git::" in sourceURL
    )
    if is_git_prefix:
        return _handle_git_prefix_url(sourceURL)

    # Check for direct domain URLs (GitHub, GitLab, Bitbucket, etc.)
    # Only route to domain handler for known git hosting providers;
    # other domains (e.g., app.terraform.io) are private registries.
    if helpers.check_for_domain(sourceURL) and _is_git_hosting_url(sourceURL):
        return _handle_domain_url(sourceURL)

    # Default to Terraform Registry (public or private) or plain HTTP Module URLs
    return _handle_registry_url(sourceURL, version_constraint)


# Protocols whose own // does not start a subfolder
_HTTP_PROTOCOLS = ("https://", "http://")
_GIT_PROTOCOLS = (*_HTTP_PROTOCOLS, "ssh://")


def _split_subfolder(
    address: str, protocols: Tuple[str, ...]
) -> Tuple[str, Optional[str]]:
    """Split an address at the // before its subfolder.

    Args:
        address: Module address, such as "https://host/repo//modules/vpc?ref=v1"
        protocols: Protocols to skip the // of

    Returns:
        The address before the //, and all that follows it (None without a //)
    """
    start = address.find("//") + 2 if address.startswith(protocols) else 0
    base, separator, subfolder = address[start:].partition("//")
    return address[:start] + base, subfolder if separator else None


def _split_ref(address: str) -> Tuple[str, str]:
    """Take the ?ref=, the tag or branch it asks for, out of an address.

    Terraform reads ``ref``, ``depth`` and ``sshkey`` itself, in any order;
    another option belongs to the address.
    """
    base, _, query = address.partition("?")
    ref, others = "", []
    for option in query.split("&") if query else []:
        name, _, value = option.partition("=")
        if name == "ref":
            ref = unquote(value)
        elif name not in ("depth", "sshkey"):
            others.append(option)
    return base + ("?" + "&".join(others) if others else ""), ref


def _handle_git_prefix_url(sourceURL: str) -> Tuple[str, str, str]:
    """Handle URLs with git:: prefix.

    Parses git:: prefixed URLs for SSH and HTTPS git repositories,
    extracting the git address, subfolder path, and tag reference.

    Args:
        sourceURL: URL with git:: prefix

    Returns:
        Tuple of (git_address, subfolder, git_tag)
    """
    # Remove git:: prefix, keeping the rest (ssh://, https://, etc.)
    gitaddress = sourceURL.split("git::", 1)[-1]

    # Normalize GitHub and GitLab SSH URLs to SCP-style (only when not using ssh:// protocol)
    if not gitaddress.startswith("ssh://"):
        gitaddress = gitaddress.replace("git@github.com/", "git@github.com:")
        gitaddress = gitaddress.replace("git@gitlab.com/", "git@gitlab.com:")

    # Extract subfolder if present (indicated by // after protocol)
    repository, subfolder = _split_subfolder(gitaddress, _GIT_PROTOCOLS)
    if subfolder is None:
        repository, git_tag = _split_ref(gitaddress)
        return repository, "", git_tag
    if not gitaddress.startswith(_GIT_PROTOCOLS):
        # An SCP-style address ends at a second //
        subfolder = subfolder.split("//")[0]
    return repository, subfolder.split("?")[0], _split_ref(subfolder)[1]


def _handle_http_archive_url(sourceURL: str) -> Tuple[str, str, str]:
    """Handle HTTP archive URLs (.tgz, .zip, etc.).

    Strips s3::/gcs:: prefixes, extracts // subfolder if present,
    and returns the download URL. No git tag is applicable.

    Args:
        sourceURL: HTTP archive URL (possibly with s3::/gcs:: prefix)

    Returns:
        Tuple of (download_url, subfolder, empty_tag)
    """
    url = sourceURL
    subfolder = ""

    # Strip s3::/gcs:: prefixes
    for prefix in ("s3::", "gcs::"):
        if url.startswith(prefix):
            url = url[len(prefix) :]

    # Extract // subfolder if present (skip protocol //)
    if url.startswith(("https://", "http://")):
        protocol_end = url.find("//") + 2
        remaining = url[protocol_end:]
        if "//" in remaining:
            repo_part, subfolder = remaining.split("//", 1)
            subfolder = subfolder.split("?")[0]
            url = url[:protocol_end] + repo_part

    return url, subfolder, ""


def _split_repository_path(sourceURL: str) -> Tuple[str, str]:
    """Split domain/owner/repo/subfolder/path into repository and subfolder."""
    parts = sourceURL.rstrip("/").split("/")
    if sourceURL.startswith(_HTTP_PROTOCOLS):
        # HTTPS URL: https://domain/owner/repo[.git] or https://domain/owner/repo/subfolder
        if len(parts) > 5:
            return "/".join(parts[:5]), "/".join(parts[5:])
        return sourceURL, ""
    if len(parts) > 3:
        # Non-HTTP URL: domain/owner/repo/subfolder
        return "https://" + "/".join(parts[:3]), "/".join(parts[3:])
    return "https://" + sourceURL, ""


def _handle_domain_url(sourceURL: str) -> Tuple[str, str, str]:
    """Handle direct domain URLs.

    Parses direct GitHub, GitLab, or other git hosting URLs, extracting
    the repository URL, subfolder path, and tag reference.

    Args:
        sourceURL: Direct domain URL (e.g., github.com/owner/repo)

    Returns:
        Tuple of (github_url, subfolder, git_tag)
    """
    # Extract git tag/branch reference if present
    sourceURL, git_tag = _split_ref(sourceURL)

    githubURL, subfolder = _split_subfolder(sourceURL, _HTTP_PROTOCOLS)
    if subfolder is None:
        githubURL, subfolder = _split_repository_path(sourceURL)
        return githubURL, subfolder, git_tag
    # e.g. github.com/owner/repo//subfolder, which names no protocol
    if sourceURL.count("//") == 1:
        githubURL = "https://" + githubURL
    return githubURL, subfolder.split("?")[0], git_tag


def _stop(message: str) -> NoReturn:
    """Show an error and end the run."""
    click.echo(click.style(f"\nERROR: {message}", fg="red", bold=True))
    exit(1)


def _discover_registry(hostname: str) -> str:
    """Address of a private registry's module API (Terraform service discovery)."""
    discovery_url = f"https://{hostname}/.well-known/terraform.json"
    try:
        disc_resp = requests.get(discovery_url, timeout=10)
        disc_resp.raise_for_status()
        discovery = disc_resp.json()
    except (requests.RequestException, ValueError):
        _stop(
            f"Service discovery failed for {hostname}. "
            f"Could not reach {discovery_url}"
        )

    modules_v1 = discovery.get("modules.v1")
    if not modules_v1:
        _stop(f"modules.v1 not found in service discovery response from {hostname}")

    domain = modules_v1
    if modules_v1.startswith("/"):
        domain = f"https://{hostname}{modules_v1}"
    if not domain.endswith("/"):
        domain += "/"
    click.echo(f"    Registry URL (service discovery): {domain}")
    return domain


def _registry_headers(hostname: str, domain: str) -> Dict[str, str]:
    """Sign-in for a private registry, from TF_TOKEN_<sanitized_hostname>.

    The token belongs to *hostname*. Discovery may name another host for
    modules.v1 (*domain*), and the token must not travel there or in clear text.
    """
    token_env_var = "TF_TOKEN_" + hostname.replace(".", "_").replace("-", "_")
    token = os.environ.get(token_env_var)
    target = urlparse(domain)
    same_host = target.scheme == "https" and target.netloc == hostname
    if token and same_host:
        return {"Authorization": "Bearer " + token}
    if token:
        warning = (
            f"{hostname} names {target.netloc or domain} for "
            f"modules; {token_env_var} is only sent to "
            f"https://{hostname}, trying anonymous access"
        )
    else:
        warning = f"{token_env_var} not set; trying anonymous registry access"
    click.echo(click.style(f"    WARNING: {warning}", fg="yellow"))
    return {}


def _registry_archive_url(
    domain: str, gitaddress: str, version_constraint: str, headers: Dict[str, str]
) -> str:
    """Archive address of a module whose registry names no repository, or "".

    Private registries such as Artifactory can expose module metadata only via
    /versions and provide the actual archive URL through /<version>/download.
    """
    try:
        versions_resp = requests.get(
            f"{domain}{gitaddress}/versions", headers=headers, timeout=10
        )
        versions_resp.raise_for_status()
        resolved_version = _select_registry_version(
            version_constraint, _extract_registry_versions(versions_resp.json())
        )
        if not resolved_version:
            return ""
        download_url = _resolve_registry_download_url(
            domain, gitaddress, resolved_version, headers
        )
    except (requests.RequestException, ValueError) as e:
        # Keep going — the generic registry error is reported when
        # no source URL could be resolved at all
        click.echo(f"  WARNING: Private registry version lookup failed: {e}")
        return ""
    if not download_url:
        return ""
    click.echo(
        f"  Resolved private registry module '{gitaddress}' to {resolved_version}"
    )
    return download_url


def _registry_version_tag(
    module_url: str,
    version_constraint: str,
    available_versions: List[str],
    headers: Dict[str, str],
) -> str:
    """Git tag of the newest version a constraint allows, or "" for the latest."""
    resolved = _resolve_version_constraint(version_constraint, available_versions)
    if not resolved:
        return ""
    # Fetch the specific version to get its git tag
    try:
        ver_resp = requests.get(
            module_url + "/" + resolved, headers=headers, timeout=10
        )
        git_tag = ver_resp.json().get("tag", "")
    except (requests.RequestException, ValueError):
        click.echo(f"  WARNING: Could not resolve version {resolved}, using latest")
        return ""
    if not git_tag:
        return ""
    click.echo(
        f"  Resolved version constraint '{version_constraint}' "
        f"to {resolved} (tag: {git_tag})"
    )
    return git_tag


def _handle_registry_url(
    sourceURL: str, version_constraint: str = ""
) -> Tuple[str, str, str]:
    """Handle Terraform Registry Module URLs.

    Resolves Terraform Registry or Terraform Enterprise module URLs to their
    underlying git repository URLs. Handles authentication for private registries.

    Args:
        sourceURL: Terraform Registry module URL
        version_constraint: Terraform version constraint (e.g., "~> 5.0")

    Returns:
        Tuple of (github_url, subfolder, git_tag)
    """
    gitaddress = sourceURL
    subfolder = ""
    headers: Dict[str, str] = {}

    # Determine if using private registry host or public registry
    if check_for_domain(sourceURL):
        hostname = urlparse("https://" + sourceURL).netloc
        registrypath = sourceURL.split(hostname, 1)
        gitaddress = registrypath[1] if len(registrypath) > 1 else ""
        gitaddress = gitaddress.lstrip("/")
        domain = _discover_registry(hostname)
        headers = _registry_headers(hostname, domain)
    else:
        # Public Terraform Registry
        domain = "https://registry.terraform.io/v1/modules/"

    # Extract subfolder if present
    if "//" in gitaddress:
        gitaddress, subfolder = gitaddress.split("//")[:2]
        subfolder = subfolder.split("?")[0]

    # Fetch module source URL from registry API
    r: Optional[requests.Response] = None
    try:
        r = requests.get(domain + gitaddress, headers=headers, timeout=10)
        resp_json = r.json()
        githubURL = resp_json.get("source", "")
    except (requests.RequestException, ValueError):
        resp_json = {}
        githubURL = ""

    available_versions = _extract_registry_versions(resp_json)
    if not githubURL:
        download_url = _registry_archive_url(
            domain, gitaddress, version_constraint, headers
        )
        if download_url:
            return download_url, subfolder, ""
        status_code = r.status_code if r is not None else "unknown"
        reason = r.reason if r is not None else "unknown"
        _stop(
            f"Cannot connect to module registry. "
            f"Check authorisation token, server address and network settings\n\n "
            f"Code: {status_code} - {reason}"
        )

    # Resolve version constraint to a git tag
    git_tag = ""
    if version_constraint:
        git_tag = _registry_version_tag(
            domain + gitaddress, version_constraint, available_versions, headers
        )

    return githubURL, subfolder, git_tag


def clone_specific_folder(repo_url: str, folder_path: str, destination: str) -> str:
    """Clone only a specific folder from a git repository using sparse checkout.

    Uses git sparse checkout to clone only a specific subdirectory from a
    repository, reducing clone time and disk usage for large repositories.

    Args:
        repo_url: Git repository URL
        folder_path: Path to specific folder within repository
        destination: Local destination path

    Returns:
        Normalized repository URL with HTTPS protocol
    """
    # Initialize empty git repository
    repo = git.Repo.init(destination)
    repo_url = "https://" + repo_url if "http" not in repo_url else repo_url

    # Get or create remote origin
    try:
        origin = repo.remote("origin")
    except ValueError:
        origin = repo.create_remote("origin", repo_url)

    # Enable sparse checkout in git config
    with repo.config_writer() as config:
        config.set_value("core", "sparseCheckout", "true")

    # Configure which folder to checkout
    sparse_checkout_file = os.path.join(destination, ".git", "info", "sparse-checkout")
    os.makedirs(os.path.dirname(sparse_checkout_file), exist_ok=True)
    with open(sparse_checkout_file, "w") as f:
        f.write(f"{folder_path}/*\n")

    # Fetch and checkout default branch (main or master)
    origin.fetch(depth=1)
    default_branch = (
        "main" if "origin/main" in [ref.name for ref in origin.refs] else "master"
    )
    repo.git.checkout(f"origin/{default_branch}")

    return repo_url


def _safe_subfolder(subfolder: str, sourceURL: str) -> str:
    """The //subfolder of a module source, kept inside the module's folder.

    Terraform refuses a subfolder that climbs out of the package, and so does
    TerraVision: "//../../.." would otherwise read or copy files from outside
    the module cache.
    """
    if not subfolder:
        return subfolder
    cleaned = os.path.normpath(subfolder.replace("\\", "/").lstrip("/"))
    if cleaned == ".":
        return ""
    if cleaned == ".." or cleaned.startswith(("../", "..\\")) or os.path.isabs(cleaned):
        click.echo(
            click.style(
                f"\nERROR: Module source {sourceURL} names a subfolder outside "
                f"the module: {subfolder}",
                fg="red",
                bold=True,
            )
        )
        exit(1)
    return cleaned


def _check_git_ref(ref: str, sourceURL: str) -> None:
    """Stop on a ?ref= that git could read as an option.

    Branch, tag and commit names never start with "-" or hold spaces or
    control characters.
    """
    if ref and (ref.startswith("-") or any(c.isspace() or ord(c) < 32 for c in ref)):
        click.echo(
            click.style(
                f"\nERROR: Module source {sourceURL} has an invalid ref: {ref!r}",
                fg="red",
                bold=True,
            )
        )
        exit(1)


# Longest wait, in seconds, to learn whether a saved copy is current. Some
# firewalls leave a connection hanging instead of refusing it.
CHECK_SECONDS: float = 5

# What this run has found out: the commit each (repository, ref) is at, "" when
# it could not be asked, and the hosts that did not answer in time.
_remote_commits: Dict[Tuple[str, str], str] = {}
_silent_hosts: Set[str] = set()


# Set by git for the hooks it runs, to name the repository they belong to.
# Any git command that inherits them works on that repository, whatever folder
# it is told to use.
_CALLING_REPOSITORY = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)


def _leave_calling_repository() -> None:
    """Keep git away from the repository whose hook started TerraVision."""
    for name in _CALLING_REPOSITORY:
        os.environ.pop(name, None)


def start_run() -> None:
    """Forget the last run's checks: a server process outlives one diagram."""
    _leave_calling_repository()
    _remote_commits.clear()
    _silent_hosts.clear()


def _host(url: str) -> str:
    """Host of a git or registry address, also of git@host:org/repo."""
    address = url.split("://", 1)[-1].split("/", 1)[0]
    return address.rsplit("@", 1)[-1].split(":", 1)[0]


def _git_quietly(args: List[str], timeout: Optional[float] = None) -> Optional[str]:
    """Run git without ever asking for a password; None when it fails.

    Output goes to a file, not a pipe: git's own helper processes keep a pipe
    open after git is stopped, and reading it would outlast the timeout.
    """
    _leave_calling_repository()
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "never",
        "GIT_ASKPASS": "true",
        "SSH_ASKPASS": "true",
        "SSH_ASKPASS_REQUIRE": "never",
    }
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.Popen(
                ["git", *args],
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,  # no terminal for ssh to ask on
            )
        except OSError:
            return None
        try:
            process.wait(timeout)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            process.kill()
            process.wait()
            raise
        output.seek(0)
        text = output.read().decode("utf-8", "replace")
    return text if process.returncode == 0 else None


def _remote_commit(url: str, ref: str) -> str:
    """Commit that *ref* (default branch if empty) is at now, "" if unknown."""
    key = (url, ref)
    if key in _remote_commits:
        return _remote_commits[key]
    _remote_commits[key] = ""
    if _host(url) in _silent_hosts:
        return ""
    # Most specific last: git clone --branch prefers a branch to a tag, and a
    # tag's ^{} entry is the commit it points to
    names = (
        [f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}", f"refs/heads/{ref}"]
        if ref
        else ["HEAD"]
    )
    try:
        listing = _git_quietly(["ls-remote", "--", url, *names], CHECK_SECONDS)
    except subprocess.TimeoutExpired:
        _silent_hosts.add(_host(url))
        return ""
    found = {}
    for line in (listing or "").splitlines():
        commit, _, name = line.partition("\t")
        found[name] = commit
    for name in names:
        _remote_commits[key] = found.get(name, _remote_commits[key])
    return _remote_commits[key]


def _registry_answers(sourceURL: str) -> bool:
    """Whether a module's registry can be reached, within CHECK_SECONDS."""
    host = _host(sourceURL) if helpers.check_for_domain(sourceURL) else ""
    host = host or "registry.terraform.io"
    if host in _silent_hosts:
        return False
    answers = []

    def ask() -> None:
        try:
            requests.get(
                f"https://{host}/.well-known/terraform.json", timeout=CHECK_SECONDS
            )
            answers.append(True)
        except requests.RequestException:
            pass

    # In a thread: the timeout of a request does not cover looking up the name
    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    thread.join(CHECK_SECONDS)
    if not answers:
        _silent_hosts.add(host)
    return bool(answers)


def _saved_commit(codepath: str) -> str:
    """Commit a saved copy is at, "" when it is not a complete clone."""
    if not os.path.isdir(os.path.join(codepath, ".git")):
        return ""
    try:
        return git.Repo(codepath).head.commit.hexsha
    except (git.GitError, ValueError, OSError):
        return ""


def _update_saved_copy(codepath: str, url: str, ref: str, commit: str) -> bool:
    """Bring a saved copy to *commit*; on failure it is left as it was."""
    if _saved_commit(codepath):
        in_copy = ["-C", codepath]
        if (
            _git_quietly([*in_copy, "fetch", "--quiet", "--", url, commit]) is not None
            or _git_quietly([*in_copy, "fetch", "--quiet", "--", url, ref or "HEAD"])
            is not None
        ) and _git_quietly([*in_copy, "reset", "--hard", commit]) is not None:
            return True
    # Not a clone, or one git cannot update: download it again beside it
    fresh = codepath + ".new"
    try:
        _clone_full_repo(url, "", ref, fresh)
    except SystemExit:
        return False
    shutil.rmtree(codepath, ignore_errors=True)
    if os.path.exists(codepath):
        shutil.rmtree(fresh, ignore_errors=True)
        return False
    os.rename(fresh, codepath)
    return True


def _use_saved_copy(codepath: str, sourceURL: str, version: str) -> str:
    """Folder of a module saved by an earlier run, updated if it has changed.

    Works without a network: when the source cannot be asked, the saved copy
    is used as it is.

    Args:
        codepath: Folder of the saved copy
        sourceURL: Source URL of the module
        version: Terraform version constraint

    Returns:
        Path of the module's folder in the saved copy
    """
    if _is_registry_source(sourceURL):
        # Only the registry knows the repository, but the folder is in the source
        url, ref = "", ""
        subfolder = sourceURL.split("://", 1)[-1].partition("//")[2].split("?")[0]
        if _registry_answers(sourceURL):
            try:
                url, subfolder, ref = get_clone_url(sourceURL, version)
            except SystemExit:
                pass
    else:
        url, subfolder, ref = get_clone_url(sourceURL, version)
    subfolder = _safe_subfolder(subfolder, sourceURL)
    _check_git_ref(ref, sourceURL)
    folder = os.path.join(codepath, subfolder)

    if url and _is_http_archive(url):
        click.echo(f"  Using the saved copy of {sourceURL}")
        return folder  # an archive has no commit to compare
    commit = _remote_commit(url, ref) if url else ""
    if commit and commit == _saved_commit(codepath):
        click.echo(f"  Using the saved copy of {sourceURL}: nothing has changed")
    elif commit and _update_saved_copy(codepath, url, ref, commit):
        click.echo(f"  Updated the saved copy of {sourceURL}")
    else:
        click.echo(
            click.style(
                f"  Could not check {sourceURL} for changes: using the saved "
                f"copy, which may be out of date",
                fg="cyan",
            )
        )
    return folder


def _terraform_package(module_dir: str) -> str:
    """Folder of the whole package Terraform downloaded *module_dir* in.

    Terraform keeps each download in its own folder beside modules.json, and a
    module in a subfolder of it may call its siblings with a relative path.
    """
    for folder in (Path(module_dir), *Path(module_dir).parents):
        if (folder.parent / "modules.json").is_file():
            return str(folder)
    return module_dir


def _use_terraform_module(
    module_dir: str, sourceURL: str, tempdir: str, module: str, module_key: str
) -> str:
    """Read a module where Terraform downloaded it, without copying it.

    Files of a remote module are recognised by ';name;' in their path, so the
    package is linked under such a name in this run's temporary folder. Where
    links are not allowed (Windows without developer mode) it is copied there.

    Args:
        module_dir: The module's folder, from modules.json
        sourceURL: Source of the module, used to name the link
        tempdir: Temporary directory of this run
        module: Name of the module call
        module_key: Its full name in modules.json, e.g. "network.subnets"

    Returns:
        Path of the module's folder, through the link
    """
    package = _terraform_package(module_dir)
    label = re.sub(r"[^\w.-]", "_", sourceURL)[:100]
    link = os.path.join(tempdir, "modules-in-use", module_key, f"{label};{module};")
    # A server process reuses its temporary folder for the next project
    if os.path.islink(link):
        os.remove(link)
    elif os.path.isdir(link):
        shutil.rmtree(link)
    os.makedirs(os.path.dirname(link), exist_ok=True)
    try:
        os.symlink(os.path.abspath(package), link, target_is_directory=True)
    except (OSError, NotImplementedError):
        shutil.copytree(package, link, ignore=shutil.ignore_patterns(".git"))
    return os.path.normpath(os.path.join(link, os.path.relpath(module_dir, package)))


def _without_subfolder(sourceURL: str) -> str:
    """A module's source without its //subfolder.

    Names the saved copy, so that modules in different subfolders of one
    source (e.g., module//subfolder) are cached correctly.
    """
    # s3::/gcs:: prefixed URLs (e.g., s3::https://...//subfolder)
    if sourceURL.startswith(("s3::", "gcs::")):
        prefix, address = sourceURL.split("::", 1)
        if not address.startswith(_HTTP_PROTOCOLS):
            return sourceURL
        return f"{prefix}::{_split_subfolder(address, _HTTP_PROTOCOLS)[0]}"
    # git:: prefixed URLs (e.g., git::https://...//subfolder), also SCP-style
    if sourceURL.startswith("git::"):
        address = sourceURL.removeprefix("git::")
        return "git::" + _split_subfolder(address, _GIT_PROTOCOLS)[0]
    # HTTP(S) URLs, registry sources, etc.
    return _split_subfolder(sourceURL, _HTTP_PROTOCOLS)[0]


def clone_files(
    sourceURL: str,
    tempdir: str,
    module: str = "main",
    version: str = "",
    terraform_modules: Optional[Dict[str, str]] = None,
    module_key: str = "",
) -> str:
    """Find a module's code, downloading it only when Terraform has not.

    Main entry point for retrieving Terraform module code. Uses the modules
    Terraform downloaded (from terraform init) where they are, then the copy
    an earlier run saved, updated if it has changed, and finally clones from
    the remote source.

    Args:
        sourceURL: Source URL of the module (git URL, registry URL, or local path)
        tempdir: Temporary directory for cloning
        module: Module name for cache organization (default: "main")
        version: Terraform version constraint (e.g., "~> 5.0")
        terraform_modules: Dict mapping module name to local directory from
            terraform's .terraform/modules/modules.json (optional)
        module_key: The module's full name there, e.g. "network.subnets"
            (default: the module name)

    Returns:
        Path to cloned module code directory
    """
    click.echo(click.style("\nLoading Sources..", fg="white", bold=True))

    module_key = module_key or module
    tf_module_dir = (terraform_modules or {}).get(module_key, "")
    if tf_module_dir and os.path.isdir(tf_module_dir):
        click.echo(f"  Using Terraform's copy of module '{module}': {tf_module_dir}")
        return _use_terraform_module(
            tf_module_dir, sourceURL, tempdir, module, module_key
        )

    # Sanitize repo name for cross-platform filesystem compatibility
    reponame = (
        _without_subfolder(sourceURL)
        .replace("/", "_")
        .replace("?", "_")
        .replace(":", "_")
        .replace("=", "_")
    )
    codepath = os.path.join(MODULE_DIR, reponame) + f";{module};"

    if os.path.exists(codepath):
        return _use_saved_copy(codepath, sourceURL, version)

    githubURL, subfolder, git_tag = get_clone_url(sourceURL, version)
    subfolder = _safe_subfolder(subfolder, sourceURL)
    _check_git_ref(git_tag, sourceURL)

    # Clone new module
    if module != "main":
        click.echo(f"  Processing External Module named '{module}': {sourceURL}")

    # Determine if source is an HTTP archive, remote URL, or local directory
    if _is_http_archive(githubURL) or _is_http_archive(sourceURL):
        # HTTP archive (e.g., .tgz, .zip from S3, GCS, or any HTTP server)
        _download_and_extract_archive(githubURL, codepath)
    else:
        # Remote source or registry URL: clone the repository
        _clone_full_repo(githubURL, subfolder, git_tag, codepath)
        if not helpers.check_for_domain(str(sourceURL)):
            click.echo(
                click.style(
                    f"  Retrieved code from registry source: {sourceURL}", fg="green"
                )
            )

    return os.path.join(codepath, subfolder)


def _clone_full_repo(githubURL: str, subfolder: str, tag: str, codepath: str) -> str:
    """Clone entire repository.

    Performs full git clone of repository with optional branch/tag checkout.
    Displays progress bar during clone operation.

    Args:
        githubURL: Git repository URL
        subfolder: Subfolder path within repository
        tag: Git tag or branch to checkout (empty for default branch)
        codepath: Local destination path for clone

    Returns:
        Subfolder path within cloned repository
    """
    _leave_calling_repository()
    # Parse URL if not already a domain URL
    if not helpers.check_for_domain(githubURL):
        githubURL, subfolder, tag = get_clone_url(githubURL)

    # Helper function for Windows read-only file removal
    def remove_readonly(func, path, exc_info):
        os.chmod(path, stat.S_IWRITE)
        func(path)

    # Clean existing directory or create new one
    if os.path.exists(codepath):
        shutil.rmtree(codepath, onerror=remove_readonly)
    os.makedirs(codepath, exist_ok=True)

    # The ref goes to git as one --branch=<ref> argument, so text after a
    # space in ?ref= can never become an option of its own
    _check_git_ref(tag, githubURL)
    options: Dict[str, Any] = {"branch": tag} if tag else {}

    # Attempt to clone repository
    try:
        git.Repo.clone_from(
            githubURL,
            str(codepath),
            progress=CloneProgress(),
            **options,
        )
    except Exception as e:
        click.echo(f"Git Error: {type(e).__name__}: {str(e)}\n\n")
        click.echo(
            click.style(
                f"\nERROR: Unable to call Git to clone repository! "
                f"Check git and SSH fingerprints and keys are correct and "
                f"ensure the repo {githubURL} is reachable via the git CLI.",
                fg="red",
                bold=True,
            )
        )
        shutil.rmtree(codepath, ignore_errors=True)
        exit(1)

    return subfolder
