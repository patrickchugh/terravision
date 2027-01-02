"""Integration tests for TerraVision CLI tool.

Tests the main commands (draw, graphdata) against real Terraform examples
from the GitHub repository to ensure end-to-end functionality.
"""

import os
import subprocess
import platform
import json
import pytest
from pathlib import Path
from typing import Dict, List, Optional

# Platform detection for cross-platform command execution
WINDOWS = platform.system() == "Windows"
PARENT_DIR = Path(__file__).parent.parent
BASE_REPO = "https://github.com/patrickchugh"
JSON_DIR = Path(__file__).parent / "json"


def assert_graphs_equal_az_independent(actual: dict, expected: dict) -> None:
    """Compare graph dicts treating AZ-to-subnet assignments as permutable.

    AWS maps logical AZ names to physical AZ IDs differently per account,
    so subnet[0] might be in euw1-az1 locally but euw1-az2 in CI.
    The graph structure is identical — each AZ has the same shape of children —
    just the specific AZ-to-subnet binding may be rotated.
    """
    az_prefix = "tv_aws_az."

    actual_az = {k: sorted(v) for k, v in actual.items() if k.startswith(az_prefix)}
    actual_rest = {k: v for k, v in actual.items() if not k.startswith(az_prefix)}

    expected_az = {k: sorted(v) for k, v in expected.items() if k.startswith(az_prefix)}
    expected_rest = {k: v for k, v in expected.items() if not k.startswith(az_prefix)}

    assert actual_rest == expected_rest, "Non-AZ graph entries don't match"
    assert set(actual_az.keys()) == set(expected_az.keys()), "AZ node names don't match"

    # The multiset of children lists must match (AZ assignment order doesn't matter)
    actual_children = sorted(actual_az.values())
    expected_children = sorted(expected_az.values())
    assert actual_children == expected_children, (
        f"AZ-to-subnet structure doesn't match.\n"
        f"Actual AZ mapping: {actual_az}\n"
        f"Expected AZ mapping: {expected_az}"
    )


def run_terravision(
    args: List[str],
    cwd: Optional[str] = None,
    extra_env: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    """Execute terravision command consistently across platforms.

    Args:
        args: Command line arguments to pass to terravision
        cwd: Working directory for command execution
        extra_env: Additional environment variables to set for the subprocess

    Returns:
        CompletedProcess object with stdout, stderr, and returncode
    """
    # Windows requires explicit Python invocation via Poetry and full path
    if WINDOWS:
        cmd = ["poetry", "run", "python", str(PARENT_DIR / "terravision.py")] + args
    else:
        cmd = [str(PARENT_DIR / "terravision/terravision.py")] + args

    env = None
    if extra_env:
        env = os.environ.copy()
        env.update(extra_env)

    result = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, env=env)
    return result


def test_help() -> None:
    """Test that help command executes successfully and displays usage information."""
    result = run_terravision(["--help"])
    assert result.returncode == 0, f"Command failed: {result.stderr}"
    assert "terravision" in result.stdout, "Help text missing 'terravision'"


@pytest.mark.parametrize(
    "json_path,expected_file",
    [
        ("wordpress-tfdata.json", "expected-wordpress.json"),
        ("bastion-tfdata.json", "bastion-expected.json"),
        ("eks-basic-tfdata.json", "expected-eks-basic.json"),
        ("eks-karpenter-tfdata.json", "expected-eks-karpenter.json"),
        ("eks-automode-tfdata.json", "expected-eks-automode.json"),
        ("eks-fargate-tfdata.json", "expected-eks-fargate.json"),
        ("eks-managed-nodes-tfdata.json", "expected-eks-managed-nodes.json"),
        ("eks-self-managed-tfdata.json", "expected-eks-self-managed.json"),
        ("static-website-tfdata.json", "expected-static-website.json"),
        (
            "api-gateway-rest-lambda-tfdata.json",
            "expected-api-gateway-rest-lambda.json",
        ),
        # Event-Driven Architecture patterns
        (
            "eventbridge-lambda-tfdata.json",
            "expected-eventbridge-lambda.json",
        ),
        (
            "sns-sqs-lambda-tfdata.json",
            "expected-sns-sqs-lambda.json",
        ),
        (
            "dynamodb-streams-lambda-tfdata.json",
            "expected-dynamodb-streams-lambda.json",
        ),
        (
            "elasticache-redis-tfdata.json",
            "expected-elasticache-redis.json",
        ),
        (
            "elasticache-replication-tfdata.json",
            "expected-elasticache-replication.json",
        ),
        # Authentication (Cognito) patterns
        (
            "cognito-api-gateway-tfdata.json",
            "expected-cognito-api-gateway.json",
        ),
        # WAF Security patterns
        (
            "waf-alb-tfdata.json",
            "expected-waf-alb.json",
        ),
        # SageMaker ML patterns
        (
            "sagemaker-endpoint-tfdata.json",
            "expected-sagemaker-endpoint.json",
        ),
        (
            "sagemaker-notebook-vpc-tfdata.json",
            "expected-sagemaker-notebook-vpc.json",
        ),
        # Step Functions patterns
        (
            "stepfunctions-lambda-tfdata.json",
            "expected-stepfunctions-lambda.json",
        ),
        (
            "stepfunctions-multi-service-tfdata.json",
            "expected-stepfunctions-multi-service.json",
        ),
        # S3 Notifications patterns
        (
            "s3-notification-lambda-tfdata.json",
            "expected-s3-notification-lambda.json",
        ),
        (
            "s3-replication-tfdata.json",
            "expected-s3-replication.json",
        ),
        # Secrets Manager patterns
        (
            "secretsmanager-lambda-tfdata.json",
            "expected-secretsmanager-lambda.json",
        ),
        (
            "secretsmanager-rds-tfdata.json",
            "expected-secretsmanager-rds.json",
        ),
        # Data Processing (Glue/Firehose) patterns
        (
            "glue-s3-tfdata.json",
            "expected-glue-s3.json",
        ),
        (
            "firehose-lambda-tfdata.json",
            "expected-firehose-lambda.json",
        ),
        (
            "firehose-sources-tfdata.json",
            "expected-firehose-sources.json",
        ),
        (
            "gcp-cloud-nat-tfdata.json",
            "expected-gcp-cloud-nat.json",
        ),
        (
            "azure-nat-gateway-tfdata.json",
            "expected-azure-nat-gateway.json",
        ),
        # Azure patterns
        (
            "azure-vm-vmss-tfdata.json",
            "expected-azure-vm-vmss.json",
        ),
        (
            "azure-appgw-lb-tfdata.json",
            "expected-azure-appgw-lb.json",
        ),
        (
            "azure-aks-tfdata.json",
            "expected-azure-aks.json",
        ),
        # GCP patterns
        (
            "gcp-us1-compute-tfdata.json",
            "expected-gcp-us1-compute.json",
        ),
        (
            "gcp-us2-igm-tfdata.json",
            "expected-gcp-us2-igm.json",
        ),
        (
            "gcp-us4-gke-tfdata.json",
            "expected-gcp-us4-gke.json",
        ),
        (
            "gcp-us8-vpc-tfdata.json",
            "expected-gcp-us8-vpc.json",
        ),
        # GCP Terraform Registry Module pattern
        (
            "gcp-us10-lb-http-tfdata.json",
            "expected-gcp-us10-lb-http.json",
        ),
        # GCP Three-Tier Web Application (comprehensive pattern with VPC, subnets, zones, IGM, Cloud SQL, Memorystore)
        (
            "gcp-three-tier-webapp-tfdata.json",
            "expected-gcp-three-tier-webapp.json",
        ),
        # Module sources (registry, GitHub shorthand, git::https, GitLab, TFC)
        (
            "module-sources-tfdata.json",
            "expected-module-sources.json",
        ),
        # Issue #187: heavily-modularised TF with nested local maps where
        # subnet/LB IDs are resolved strings in the plan rather than HCL
        # references. Exercises place_resources_in_subnets,
        # place_regional_nat_gateways, LB-per-subnet expansion, AZ-based
        # ALB↔ECS pairing, VPC↔AZ linking, and placeholder node cleanup.
        (
            "nested-modules-tfdata.json",
            "expected-nested-modules.json",
        ),
        # One module folder called three times, once with for_each (issues
        # #294, #295): every call and instance links only to its own bucket.
        (
            "multi-call-module-tfdata.json",
            "expected-multi-call-module.json",
        ),
        # A state-backend module with a count resource, called twice plainly
        # and once with for_each (issue #294 follow-up): the count resource's
        # metadata stays its own, so each instance gets only its four links.
        (
            "module-count-in-foreach-tfdata.json",
            "expected-module-count-in-foreach.json",
        ),
        # An agent on Bedrock AgentCore, all in Terraform (issue #315): the
        # runtime calls its gateway, memory, tools and table; the gateway
        # calls each Lambda tool directly; the parts share one box.
        (
            "agentcore-tfdata.json",
            "expected-agentcore.json",
        ),
        # The same on Azure AI Foundry and on Google Cloud (issue #336): one
        # box for the agent platform, one-way arrows from each part to what
        # it uses, and grants as dashed arrows. Their Terraform is in
        # tests/fixtures (ai_foundry_agent, agent_engine).
        (
            "azure-ai-foundry-agent-tfdata.json",
            "expected-azure-ai-foundry-agent.json",
        ),
        (
            "gcp-agent-engine-tfdata.json",
            "expected-gcp-agent-engine.json",
        ),
    ],
)
def test_graphdata_output(
    json_path: str, expected_file: str, tmp_path: Path, request
) -> None:
    """Test graphdata command generates correct JSON output.

    Validates that the graphdata command correctly parses Terraform code
    and produces JSON matching expected resource relationships.

    Args:
        repo_path: Path within the GitHub repository to test
        expected_file: Expected JSON output file for comparison
        tmp_path: Pytest fixture providing temporary directory
    """
    # Construct full GitHub repository URL with subfolder
    local_json = JSON_DIR / json_path
    expected_path = JSON_DIR / expected_file
    output_file = tmp_path / "output.json"

    # Execute graphdata command
    result = run_terravision(
        [
            "graphdata",
            "--source",
            local_json,
            "--outfile",
            output_file.name,
            "--debug",
        ],
        cwd=str(tmp_path),
    )

    assert result.returncode == 0, f"Command failed: {result.stderr}"
    assert output_file.exists(), f"Output file not created: {output_file}"

    # Load actual output
    with open(output_file) as f:
        actual = json.load(f)

    # Update snapshot or compare
    if request.config.getoption("--snapshot-update"):
        with open(expected_path, "w") as f:
            json.dump(actual, f, indent=2, sort_keys=True)
            f.write("\n")
        pytest.skip(f"Snapshot updated: {expected_path.name}")
    else:
        with open(expected_path) as f:
            expected = json.load(f)
        assert actual == expected, "JSON output doesn't match expected"


FIXTURES_DIR = Path(__file__).parent / "fixtures" / "aws_terraform"


@pytest.mark.parametrize(
    "source,expected_file",
    [
        # Twice, on one worker in this order, when run in parallel (xdist
        # loadgroup): the first run downloads the module, the second must
        # find it in the cache
        pytest.param(
            f"{BASE_REPO}/testcase-bastion.git//examples",
            "expected-bastion-live.json",
            marks=pytest.mark.xdist_group("module-cache"),
            id="bastion-download",
        ),
        pytest.param(
            f"{BASE_REPO}/testcase-bastion.git//examples",
            "expected-bastion-live.json",
            marks=pytest.mark.xdist_group("module-cache"),
            id="bastion-cached",
        ),
        (
            "https://github.com/patrickchugh/terraform-examples.git//aws//wordpress_fargate",
            "expected-wordpress-live.json",
        ),
        # Also replayed above. Planning the most common EKS pattern live with
        # the newest provider catches releases that change the plan's shape;
        # the other EKS patterns share its cluster and are replay-only
        pytest.param(
            str(FIXTURES_DIR / "eks_karpenter"),
            "expected-eks-karpenter.json",
            id="fixture-eks_karpenter",
        ),
    ],
)
@pytest.mark.slow
def test_live_source(source: str, expected_file: str, tmp_path: Path, request) -> None:
    """Test graphdata against live sources (git repos and local fixtures).

    The bastion source is listed twice to verify module cache correctness
    (first run downloads, second run uses cache).

    --upgrade keeps these on the newest provider, as users are. Otherwise a
    stale .terraform.lock.hcl left in a local fixture holds an old one.
    """
    expected_path = JSON_DIR / expected_file
    output_file = tmp_path / "output.json"

    with open(expected_path) as f:
        expected = json.load(f)

    result = run_terravision(
        [
            "graphdata",
            "--source",
            source,
            "--outfile",
            output_file.name,
            "--upgrade",
        ],
        cwd=str(tmp_path),
    )

    assert result.returncode == 0, f"graphdata failed: {result.stderr}"
    assert output_file.exists(), "Output file not created"

    with open(output_file) as f:
        actual = json.load(f)

    if request.config.getoption("--snapshot-update"):
        with open(expected_path, "w") as f:
            json.dump(actual, f, indent=2, sort_keys=True)
            f.write("\n")
        pytest.skip(f"Snapshot updated: {expected_path.name}")
    else:
        assert_graphs_equal_az_independent(actual, expected)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
