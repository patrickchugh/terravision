"""Plan Terraform without cloud credentials (issues #300 and #307).

``terraform plan`` starts each provider, and the AWS, Azure and Google
providers check their credentials when they start. TerraVision never reads state or
calls a cloud API itself, so for code that creates resources and looks
nothing up, placeholder credentials are enough to plan it.

With ``--mockcreds``, or automatically when a plan fails because there are no
usable credentials, the run-time override file TerraVision already writes
(``terravision_override.tf``) gets a provider block per provider
configuration in the root module, aliases included, with placeholder keys,
the user's profile and role assumption cleared, and every start-up check
turned off. The file is removed after the run, as before.

The Azure providers sign in while they start, with no setting to skip it, so
they are pointed at a stand-in sign-in service on this machine for the length
of the plan (``azure_signin.py``). That works on Linux only, which includes
Docker, most CI jobs and AI sandboxes.

What placeholder credentials cannot do is answer data sources that look up
existing resources (an AMI, an existing VPC): those fail, and the error names
them.
"""

import glob
import os
import re
from typing import Any, Dict, List, Optional, Set

from lark.exceptions import LarkError

import modules.azure_signin as azure_signin
import modules.helpers as helpers

AZURE = ("azurerm", "azuread")
SUPPORTED = ("aws", "google", "google-beta", *AZURE)

AZURE_NEEDS_LOGIN = (
    "Azure code needs a login to plan on this computer: the azurerm provider "
    "signs in when it starts, and placeholder credentials for it work only on "
    "Linux with openssl installed. Sign in with `az login` (read-only access is "
    "enough), run TerraVision's Docker image, or plan elsewhere and draw with "
    "--planfile and --graphfile."
)

# Settings that choose another way to sign in to Azure. Each is cleared when
# the code uses it, and only then: older provider versions lack some of them.
_AZURE_SIGN_IN_SETTINGS = (
    "ado_pipeline_service_connection_id",
    "auxiliary_tenant_ids",
    "client_certificate",
    "client_certificate_password",
    "client_certificate_path",
    "client_id_file_path",
    "client_secret_file_path",
    "oidc_request_token",
    "oidc_request_url",
    "oidc_token",
    "oidc_token_file_path",
    "resource_providers_to_register",
    "use_aks_workload_identity",
)

# Messages the providers give when there are no usable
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
            r"unable to build authorizer",
            r"could not configure \w+ Authorizer",
            r"AADSTS\d+",
            r"run:? [`'\"]?az login",
            r"subscription.?id\W+is a required provider property",
            r"subscription ID could not be determined",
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


def _lock_file(codepath: str) -> str:
    """The provider lock file Terraform writes on init, or "" without one."""
    try:
        with open(
            os.path.join(codepath, ".terraform.lock.hcl"), encoding="utf-8"
        ) as handle:
            return handle.read()
    except OSError:
        return ""


def providers_in_lock(codepath: str) -> Set[str]:
    """Provider short names (aws, google...) in the lock file after init."""
    return set(re.findall(r'provider\s+"[^"]*/([\w-]+)"', _lock_file(codepath)))


def _parse_tf_file(path: str) -> Dict[str, Any]:
    """One file's parsed HCL, or {} with a warning when it cannot be read."""
    try:
        with open(path, encoding="utf-8") as handle:
            return helpers.load_hcl(handle)
    except (OSError, ValueError, LarkError) as err:
        # One unreadable file must not stop the run: its provider blocks
        # are then not overridden, and the plan says so if that matters
        reason = str(err).splitlines()[0] if str(err) else type(err).__name__
        print(f"  WARNING: cannot read {path} for provider blocks: {reason}")
        return {}


def provider_blocks(codepath: str) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Provider name -> alias ("" for the default) -> its block in the code."""
    found: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for path in sorted(glob.glob(os.path.join(codepath, "*.tf"))):
        if os.path.basename(path).endswith("_override.tf"):
            continue
        for block in _parse_tf_file(path).get("provider", []):
            for name, config in block.items():
                config = config if isinstance(config, dict) else {}
                alias = str(config.get("alias") or "")
                found.setdefault(name, {})[alias] = config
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


def _lock_major_version(codepath: str, name: str) -> int:
    """Major version of a provider in the lock file; 0 when not there."""
    found = re.search(
        rf'provider\s+"[^"]*/{re.escape(name)}"\s*{{\s*version\s*=\s*"(\d+)',
        _lock_file(codepath),
    )
    return int(found.group(1)) if found else 0


def _azure_block(
    name: str, alias: str, config: Optional[Dict[str, Any]], host: str, major: int
) -> str:
    """Placeholder credentials for one Azure provider configuration.

    ``config`` is the block in the code, or None when the code has none.
    """
    settings = {
        "metadata_host": f'"{host}"',
        "tenant_id": f'"{azure_signin.TENANT}"',
        "client_id": f'"{azure_signin.CLIENT}"',
        "client_secret": '"mock"',
        "use_cli": "false",
        "use_msi": "false",
        "use_oidc": "false",
    }
    if alias:
        settings["alias"] = f'"{alias}"'
    if name == "azurerm":
        settings["subscription_id"] = f'"{azure_signin.SUBSCRIPTION}"'
        # Registering resource providers calls Azure; 4.0 renamed the setting
        if major >= 4:
            settings["resource_provider_registrations"] = '"none"'
        else:
            settings["skip_provider_registration"] = "true"
    for setting in _AZURE_SIGN_IN_SETTINGS:
        if setting in (config or {}):
            settings[setting] = "null"
    lines = [f'provider "{name}" {{']
    lines += [f"  {key} = {value}" for key, value in settings.items()]
    if name == "azurerm" and config is None:
        lines.append("  features {}")
    return "\n".join(lines + ["}"])


def mock_blocks(codepath: str, azure_host: str = "") -> str:
    """Override provider blocks with placeholder credentials for this code.

    ``azure_host`` is where the stand-in Azure sign-in service listens.
    """
    in_use = providers_in_lock(codepath)
    in_code = provider_blocks(codepath)
    blocks = []
    for name in SUPPORTED:
        if name not in in_use and name not in in_code:
            continue
        configs = in_code.get(name, {})
        for alias in sorted(set(configs) | {""}):
            if name == "aws":
                blocks.append(_aws_block(alias))
            elif name in AZURE:
                major = _lock_major_version(codepath, name)
                blocks.append(
                    _azure_block(name, alias, configs.get(alias), azure_host, major)
                )
            else:
                blocks.append(_google_block(name, alias))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def uses_azure(codepath: str) -> bool:
    """Whether the code uses a provider that signs in to Azure."""
    return bool(providers_in_lock(codepath) & set(AZURE))


def mock_env(env: Dict[str, str]) -> Dict[str, str]:
    """The plan's environment with placeholder credentials.

    Real credentials in the environment are removed so they cannot be used,
    and a region is set for code whose provider block names none.
    """
    env = {
        k: v
        for k, v in env.items()
        if not k.startswith(
            ("AWS_PROFILE", "AWS_ACCESS_KEY", "AWS_SECRET", "AWS_SESSION", "ARM_")
        )
        and k not in ("GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CREDENTIALS")
    }
    env.setdefault("AWS_REGION", env.get("AWS_DEFAULT_REGION", "us-east-1"))
    return env
