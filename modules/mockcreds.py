"""Plan AWS and Google Cloud Terraform without cloud credentials (issue #300).

``terraform plan`` starts each provider, and the AWS and Google providers
check their credentials when they start. TerraVision never reads state or
calls a cloud API itself, so for code that creates resources and looks
nothing up, placeholder credentials are enough to plan it.

With ``--mockcreds``, or automatically when a plan fails because there are no
usable credentials, the run-time override file TerraVision already writes
(``terravision_override.tf``) gets a provider block per provider
configuration in the root module, aliases included, with placeholder keys,
the user's profile and role assumption cleared, and every start-up check
turned off. The file is removed after the run, as before.

What placeholder credentials cannot do:

- answer data sources that look up existing resources (an AMI, an existing
  VPC): those fail, and the error names them;
- start the Azure provider, which signs in to Microsoft Entra ID while it
  starts, with no option to skip that (an idea for later: issue #307).
"""

import glob
import os
import re
from typing import Dict, List, Set

from lark.exceptions import LarkError

import modules.helpers as helpers

SUPPORTED = ("aws", "google", "google-beta")

AZURE_NEEDS_LOGIN = (
    "Azure code needs a login to plan: the azurerm provider signs in to "
    "Microsoft Entra ID when it starts, and has no setting to skip that. Sign "
    "in with `az login` (read-only access is enough), or plan elsewhere and "
    "draw with --planfile and --graphfile."
)

# Messages the AWS and Google providers give when there are no usable
# credentials, or when the ones found are invalid or expired
_CREDENTIAL_ERRORS = re.compile(
    "|".join(
        [
            r"No valid credential sources found",
            r"failed to refresh cached credentials",
            r"NoCredentialProviders",
            r"InvalidClientTokenId",
            r"UnrecognizedClientException",
            r"ExpiredToken",
            r"security token included in the request is (invalid|expired)",
            r"failed to get shared config profile",
            r"SSO session.*(expired|invalid)",
            r"error configuring Terraform AWS Provider",
            r"could not find default credentials",
            r"google: could not find default credentials",
            r"Attempted to load application default credentials",
            r"oauth2: cannot fetch token",
        ]
    ),
    re.IGNORECASE,
)


def is_credential_error(output: str) -> bool:
    """Whether a failed plan's output says credentials are missing or bad."""
    return bool(_CREDENTIAL_ERRORS.search(output or ""))


def data_sources_in_error(output: str) -> List[str]:
    """The data sources a failed plan names in its errors."""
    found = re.findall(
        r"with ((?:module\.[\w-]+(?:\[[^\]]*\])?\.)*data\.[\w-]+\.[\w-]+(?:\[[^\]]*\])?)",
        output or "",
    )
    return sorted(set(found))


def providers_in_lock(codepath: str) -> Set[str]:
    """Provider short names (aws, google...) in the lock file after init."""
    path = os.path.join(codepath, ".terraform.lock.hcl")
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        return set()
    return set(re.findall(r'provider\s+"[^"]*/([\w-]+)"', text))


def provider_aliases(codepath: str) -> Dict[str, Set[str]]:
    """Provider name -> its aliases ("" for the default) in the root module."""
    found: Dict[str, Set[str]] = {}
    for path in sorted(glob.glob(os.path.join(codepath, "*.tf"))):
        if os.path.basename(path).endswith("_override.tf"):
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                parsed = helpers.load_hcl(handle)
        except (OSError, ValueError, LarkError) as err:
            # One unreadable file must not stop the run: its provider blocks
            # are then not overridden, and the plan says so if that matters
            reason = str(err).splitlines()[0] if str(err) else type(err).__name__
            print(f"  WARNING: cannot read {path} for provider blocks: {reason}")
            continue
        for block in parsed.get("provider", []):
            for name, config in block.items():
                alias = (
                    (config or {}).get("alias", "") if isinstance(config, dict) else ""
                )
                found.setdefault(name, set()).add(str(alias or ""))
    return found


def _aws_block(alias: str) -> str:
    lines = ['provider "aws" {']
    if alias:
        lines.append(f'  alias                       = "{alias}"')
    lines += [
        '  access_key                  = "mock"',
        '  secret_key                  = "mock"',
        "  profile                     = null",
        "  shared_config_files         = []",
        "  shared_credentials_files    = []",
        "  skip_credentials_validation = true",
        "  skip_requesting_account_id  = true",
        "  skip_metadata_api_check     = true",
        "  skip_region_validation      = true",
        # Replaces any role assumption in the user's block: assuming a role
        # calls AWS STS
        "  assume_role {",
        "    role_arn = null",
        "  }",
        "  assume_role_with_web_identity {",
        "    role_arn = null",
        "  }",
        "}",
    ]
    return "\n".join(lines)


def _google_block(name: str, alias: str) -> str:
    lines = [f'provider "{name}" {{']
    if alias:
        lines.append(f'  alias        = "{alias}"')
    lines += [
        "  credentials  = null",
        '  access_token = "mock"',
        "}",
    ]
    return "\n".join(lines)


def mock_blocks(codepath: str) -> str:
    """Override provider blocks with placeholder credentials for this code."""
    in_use = providers_in_lock(codepath)
    aliases = provider_aliases(codepath)
    blocks = []
    for name in SUPPORTED:
        if name not in in_use and name not in aliases:
            continue
        for alias in sorted(aliases.get(name, set()) | {""}):
            if name == "aws":
                blocks.append(_aws_block(alias))
            else:
                blocks.append(_google_block(name, alias))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def needs_azure_login(codepath: str) -> bool:
    return "azurerm" in providers_in_lock(codepath)


def mock_env(env: Dict[str, str]) -> Dict[str, str]:
    """The plan's environment with placeholder credentials.

    Real credentials in the environment are removed so they cannot be used,
    and a region is set for code whose provider block names none.
    """
    env = {
        k: v
        for k, v in env.items()
        if not k.startswith(
            ("AWS_PROFILE", "AWS_ACCESS_KEY", "AWS_SECRET", "AWS_SESSION")
        )
        and k not in ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CREDENTIALS")
    }
    env.setdefault("AWS_REGION", env.get("AWS_DEFAULT_REGION", "us-east-1"))
    return env
