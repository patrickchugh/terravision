"""Planning Terraform without cloud credentials (issues #300 and #307)."""

import os
import subprocess
from pathlib import Path

import pytest

from modules import azure_signin, mockcreds

ROOT = Path(__file__).resolve().parents[1]

LOCK = """
provider "registry.terraform.io/hashicorp/aws" {
  version = "6.0.0"
}
provider "registry.terraform.io/hashicorp/google" {
  version = "7.0.0"
}
"""


@pytest.fixture
def code(tmp_path):
    (tmp_path / ".terraform.lock.hcl").write_text(LOCK)
    (tmp_path / "main.tf").write_text("""
provider "aws" {
  region  = "eu-west-1"
  profile = "prod"
  assume_role {
    role_arn = "arn:aws:iam::123456789012:role/deploy"
  }
}
provider "aws" {
  alias  = "dr"
  region = "us-east-1"
}
resource "aws_s3_bucket" "a" {
  bucket = "a"
}
""")
    return str(tmp_path)


def test_one_block_per_provider_configuration(code):
    blocks = mockcreds.mock_blocks(code)
    assert blocks.count('provider "aws" {') == 2
    assert 'alias                       = "dr"' in blocks
    assert blocks.count('provider "google" {') == 1
    assert "profile                     = null" in blocks
    assert "role_arn = null" in blocks
    assert 'access_token = "mock"' in blocks


AZURE_CODE = """
provider "azurerm" {
  features {}
  subscription_id                 = "11111111-1111-1111-1111-111111111111"
  client_certificate_path         = "/real/cert.pfx"
  resource_provider_registrations = "core"
}
provider "azurerm" {
  alias = "hub"
  features {}
}
data "azurerm_client_config" "me" {}
data "azurerm_subscription" "current" {}
resource "azurerm_resource_group" "main" {
  name     = "rg-${data.azurerm_subscription.current.subscription_id}"
  location = "uksouth"
}
resource "azurerm_key_vault" "main" {
  name                       = "kv-main"
  location                   = "uksouth"
  resource_group_name        = azurerm_resource_group.main.name
  tenant_id                  = data.azurerm_client_config.me.tenant_id
  sku_name                   = "standard"
  rbac_authorization_enabled = true
}
"""


def _azure_lock(folder, version):
    (folder / ".terraform.lock.hcl").write_text(
        'provider "registry.terraform.io/hashicorp/azurerm" {\n'
        f'  version = "{version}"\n}}\n'
    )


def test_azure_signs_in_to_the_stand_in_service(tmp_path):
    _azure_lock(tmp_path, "5.16.0")
    (tmp_path / "main.tf").write_text(AZURE_CODE)
    assert mockcreds.uses_azure(str(tmp_path))
    blocks = mockcreds.mock_blocks(str(tmp_path), "127.0.0.1:1234")
    assert blocks.count('provider "azurerm" {') == 2
    assert blocks.count('metadata_host = "127.0.0.1:1234"') == 2
    assert blocks.count('resource_provider_registrations = "none"') == 2
    assert 'alias = "hub"' in blocks
    # Cleared only where the code sets it: not every version has the setting
    assert blocks.count("client_certificate_path = null") == 1
    assert "11111111" not in blocks
    # Both blocks are in the code, with their own features block
    assert "features" not in blocks


def test_azure_code_without_a_provider_block_gets_a_whole_one(tmp_path):
    _azure_lock(tmp_path, "3.117.0")
    blocks = mockcreds.mock_blocks(str(tmp_path), "127.0.0.1:1234")
    assert "features {}" in blocks
    assert "skip_provider_registration = true" in blocks
    assert "resource_provider_registrations" not in blocks


@pytest.mark.parametrize(
    "output",
    [
        "Error: No valid credential sources found",
        "Error: failed to get shared config profile, prod",
        "operation error STS: GetCallerIdentity, InvalidClientTokenId",
        "google: could not find default credentials. See https://...",
        "unable to build authorizer for Resource Manager API: could not configure "
        "AzureCli Authorizer: could not parse Azure CLI version",
        "AADSTS700082: The refresh token has expired due to inactivity",
    ],
)
def test_credential_errors_are_recognised(output):
    assert mockcreds.is_credential_error(output)


def test_other_errors_are_not():
    assert not mockcreds.is_credential_error('Error: Unsupported argument "bucket2"')


def test_data_sources_are_named():
    output = """
Error: reading EC2 AMIs: operation error EC2: DescribeImages, AuthFailure
  with data.aws_ami.linux,
  on main.tf line 3, in data "aws_ami" "linux":
Error: reading VPC
  with module.net.data.aws_vpc.shared,
"""
    assert mockcreds.data_sources_in_error(output) == [
        "data.aws_ami.linux",
        "module.net.data.aws_vpc.shared",
    ]


def test_environment_loses_real_credentials_and_gains_a_region():
    env = mockcreds.mock_env(
        {
            "AWS_PROFILE": "prod",
            "AWS_ACCESS_KEY_ID": "AKIA",
            "AWS_SECRET_ACCESS_KEY": "x",
            "AWS_SESSION_TOKEN": "y",
            "GOOGLE_APPLICATION_CREDENTIALS": "/key.json",
            "ARM_CLIENT_SECRET": "z",
            "PATH": "/bin",
        }
    )
    assert env == {"PATH": "/bin", "AWS_REGION": "us-east-1"}


def _no_credentials():
    """This machine's environment with no AWS or Azure credentials in it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "ARM_"))}
    env["AWS_CONFIG_FILE"] = os.devnull
    env["AWS_SHARED_CREDENTIALS_FILE"] = os.devnull
    return env


def _draw(code, tmp_path, env, *arguments):
    """Run graphdata on the code; return the graph file's text and the output."""
    out = tmp_path / "out"
    out.mkdir()
    command = [str(ROOT / "terravision" / "terravision.py"), "graphdata"]
    command += ["--source", code, "--outfile", "g.json", *arguments]
    result = subprocess.run(command, cwd=out, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    return (out / "g.json").read_text(), result.stdout


@pytest.mark.slow
def test_plan_without_credentials_falls_back(tmp_path, code):
    """Terraform downloads the AWS provider, so this runs with the slow tests."""
    env = _no_credentials()
    # Only AWS here: drop the google entry the fixture's lock file adds
    os.remove(os.path.join(code, ".terraform.lock.hcl"))
    graph, output = _draw(code, tmp_path, env)
    assert "placeholder credentials" in output
    assert '"aws_s3_bucket.a"' in graph
    assert not (Path(code) / "terravision_override.tf").exists()


@pytest.mark.slow
@pytest.mark.skipif(
    not azure_signin.is_supported(), reason="Terraform trusts the server on Linux only"
)
@pytest.mark.parametrize("arguments", [(), ("--mockcreds",)])
def test_azure_plan_without_a_login(tmp_path, arguments):
    """The latest azurerm signs in to the stand-in service and plans."""
    code = tmp_path / "code"
    code.mkdir()
    (code / "main.tf").write_text(AZURE_CODE.replace("/real/cert.pfx", "/no/such.pfx"))
    graph, output = _draw(str(code), tmp_path, _no_credentials(), *arguments)
    assert "placeholder credentials" in output
    assert '"azurerm_resource_group.main"' in graph
    assert '"azurerm_key_vault.' in graph
    assert not (code / "terravision_override.tf").exists()
