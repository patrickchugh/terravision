"""Planning AWS and Google Cloud Terraform without credentials (issue #300)."""

import os
import subprocess
from pathlib import Path

import pytest

from modules import mockcreds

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


def test_azure_is_reported(tmp_path):
    (tmp_path / ".terraform.lock.hcl").write_text(
        'provider "registry.terraform.io/hashicorp/azurerm" {\n}\n'
    )
    assert mockcreds.needs_azure_login(str(tmp_path))
    assert mockcreds.mock_blocks(str(tmp_path)) == ""


@pytest.mark.parametrize(
    "output",
    [
        "Error: No valid credential sources found",
        "Error: failed to get shared config profile, prod",
        "operation error STS: GetCallerIdentity, InvalidClientTokenId",
        "google: could not find default credentials. See https://...",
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
            "PATH": "/bin",
        }
    )
    assert env == {"PATH": "/bin", "AWS_REGION": "us-east-1"}


@pytest.mark.slow
def test_plan_without_credentials_falls_back(tmp_path, code):
    """Terraform downloads the AWS provider, so this runs with the slow tests."""
    env = dict(os.environ)
    for name in list(env):
        if name.startswith("AWS_"):
            del env[name]
    env["AWS_CONFIG_FILE"] = os.devnull
    env["AWS_SHARED_CREDENTIALS_FILE"] = os.devnull
    # Only AWS here: drop the google entry the fixture's lock file adds
    os.remove(os.path.join(code, ".terraform.lock.hcl"))
    out = tmp_path / "out"
    out.mkdir()
    result = subprocess.run(
        [
            str(ROOT / "terravision" / "terravision.py"),
            "graphdata",
            "--source",
            code,
            "--outfile",
            "g.json",
        ],
        cwd=out,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    assert "placeholder credentials" in result.stdout
    assert '"aws_s3_bucket.a"' in (out / "g.json").read_text()
    assert not (Path(code) / "terravision_override.tf").exists()
