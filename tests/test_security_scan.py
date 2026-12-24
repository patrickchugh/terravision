"""Security findings on the interactive HTML diagram (issue #317).

The scanners are not installed in CI: their output for the WordPress replay
was recorded once (tests/json/scan-*-wordpress.json) and the scanner call
is replaced with it.
"""

import json
import re
from pathlib import Path

import pytest

from modules import html_renderer, security_scan

JSON = Path(__file__).parent / "json"


@pytest.fixture
def wordpress():
    return json.loads((JSON / "wordpress-tfdata.json").read_text())


def _recorded(monkeypatch, scanner):
    output = (JSON / f"scan-{scanner}-wordpress.json").read_text()
    monkeypatch.setattr(security_scan, "pick_scanner", lambda choice: scanner)
    monkeypatch.setattr(security_scan, "_run", lambda name, path: output)


def test_checkov_findings_keep_their_exact_addresses(monkeypatch, wordpress):
    _recorded(monkeypatch, "checkov")
    messages = security_scan.attach_findings(wordpress, "checkov")
    placed = wordpress["security_findings"]["by_address"]
    assert wordpress["security_findings"]["scanner"] == "checkov"
    assert "module.alb.aws_lb.this[0]" in placed
    assert all(f["severity"] == "UNRATED" for f in placed["aws_rds_cluster.this"])
    assert "48 finding(s)" in messages[0]
    assert "Prisma Cloud" in messages[1]


def test_trivy_findings_are_rated_and_matched_by_name(monkeypatch, wordpress):
    _recorded(monkeypatch, "trivy")
    messages = security_scan.attach_findings(wordpress, "trivy")
    placed = wordpress["security_findings"]["by_address"]
    # A module resource's hashed name finds its plan address
    assert "module.alb.aws_lb.this[0]~1" in placed
    severities = {f["severity"] for items in placed.values() for f in items}
    assert {"CRITICAL", "HIGH", "MEDIUM", "LOW"} <= severities
    # Worst first within a resource
    sg = placed["aws_security_group.alb"]
    assert sg[0]["severity"] == "CRITICAL"
    assert "4 critical" in messages[0]


def test_findings_land_on_drawn_nodes_and_boxes(monkeypatch, wordpress):
    _recorded(monkeypatch, "trivy")
    security_scan.attach_findings(wordpress, "trivy")
    drawn = {
        "aws_cloudfront_distribution.this",
        "aws_cloudwatch_log_group.cloudwatch",
        "aws_rds_aurora_mysql.this~1",
        "aws_security_group.alb_elb~1",
        "aws_security_group.efs~1",
        "aws_ecs_cluster.ecs",
        "module.vpc.aws_vpc.this[0]~1",
    }
    by_node = html_renderer._findings_by_drawn_node(
        wordpress["security_findings"]["by_address"], drawn, {}, wordpress
    )
    ids = {node: {f["id"] for f in items} for node, items in by_node.items()}
    # Consolidated, variant and renamed nodes all get their resource's findings
    assert "AWS-0017" in ids["aws_cloudwatch_log_group.cloudwatch"]
    assert "AWS-0077" in ids["aws_rds_aurora_mysql.this~1"]
    assert "AWS-0104" in ids["aws_security_group.alb_elb~1"]
    assert "AWS-0034" in ids["aws_ecs_cluster.ecs"]
    assert "AWS-0178" in ids["module.vpc.aws_vpc.this[0]~1"]


def test_graph_files_cannot_be_scanned():
    with pytest.raises(security_scan.ScanError, match="needs a Terraform plan"):
        security_scan.scan({"graphdict": {}}, "auto")


def test_missing_scanner_says_how_to_install(monkeypatch):
    monkeypatch.setattr(security_scan.shutil, "which", lambda name: None)
    with pytest.raises(security_scan.ScanError, match="pip install checkov"):
        security_scan.pick_scanner("auto")
    with pytest.raises(security_scan.ScanError, match="trivy is not installed"):
        security_scan.pick_scanner("trivy")


def test_auto_prefers_checkov(monkeypatch):
    monkeypatch.setattr(security_scan.shutil, "which", lambda name: f"/bin/{name}")
    assert security_scan.pick_scanner("auto") == "checkov"


def test_page_carries_the_findings(monkeypatch, wordpress, tmp_path):
    _recorded(monkeypatch, "trivy")
    security_scan.attach_findings(wordpress, "trivy")
    monkeypatch.chdir(tmp_path)
    html_renderer.render_html(wordpress, False, "page", "wordpress")
    page = (tmp_path / "page.html").read_text()
    data = json.loads(
        re.search(r"var TERRAVISION_DATA = (\{.*?\});\n", page, re.S).group(1)
    )
    assert data["security"]["scanner"] == "trivy"
    assert data["security"]["by_node"]
    assert 'id="btn-security"' in page


def test_visualise_without_a_scanner_still_makes_the_page(tmp_path):
    """The scan is optional: no scanner is a warning, not a failed run."""
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    # A PATH with Terraform's and Graphviz's folders but no scanner
    import shutil

    folders = {
        str(Path(shutil.which(tool)).parent)
        for tool in ("dot", "terraform", "git")
        if shutil.which(tool)
    }
    path = ":".join(
        f
        for f in sorted(folders)
        if not any(Path(f, s).exists() for s in ("checkov", "trivy"))
    )
    import os
    import sys

    env = dict(os.environ, PATH=path + ":" + str(Path(sys.executable).parent))
    result = subprocess.run(
        [
            sys.executable,
            str(root / "terravision" / "terravision.py"),
            "visualise",
            "--source",
            str(root / "tests" / "json" / "agentcore-tfdata.json"),
            "--outfile",
            "page",
            "--security",
            "auto",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "security scan skipped" in result.stdout
    assert list(tmp_path.glob("page*.html"))


def test_mcp_page_without_a_scanner_reports_it(monkeypatch, tmp_path):
    from modules import mcp_service

    real_which = security_scan.shutil.which
    monkeypatch.setattr(
        security_scan.shutil,
        "which",
        lambda name, *a, **k: (
            None if name in ("checkov", "trivy") else real_which(name)
        ),
    )
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    monkeypatch.chdir(tmp_path)
    result = mcp_service.run_interactive_html(
        source=str(root / "tests" / "json" / "agentcore-tfdata.json"),
        outfile="page",
        security="auto",
    )
    assert __import__("pathlib").Path(result["path"]).exists()
    assert any("Security scan skipped" in m for m in result["messages"])
