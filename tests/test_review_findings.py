"""Passing on what a review found (issues #396 and #397): the findings file,
the MCP result, the Markdown and CSV, and how code and state are compared.
"""

import csv
import io
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from modules import (
    html_renderer,
    mcp_service,
    review_findings,
    security_scan,
    state_differences,
    state_reader,
)
from modules.redaction import redact
from terravision import terravision as tv

JSON = Path(__file__).parent / "json"
WORDPRESS = JSON / "wordpress-tfdata.json"
SCHEMA = (
    Path(__file__).parents[1]
    / "docs"
    / "schemas"
    / "terravision-findings-1.0.schema.json"
)
SECRET = "hunter2-do-not-leak"


def _state(tmp_path):
    """The WordPress resources as deployed: one setting and one container
    variable changed, one resource missing, one the code does not have."""
    plan = json.loads(WORDPRESS.read_text())["plandata"]["resource_changes"]
    resources = []
    for change in plan:
        after = change["change"]["after"]
        unknown = change["change"].get("after_unknown") or {}
        if change["mode"] != "managed" or change["type"].startswith("aws_cloudfront"):
            continue
        values = {k: v for k, v in after.items() if unknown.get(k) is not True}
        if change["address"] == "aws_ecs_service.this":
            values["desired_count"] = 7
        resources.append(
            {"address": change["address"], "mode": "managed", "values": values}
        )
    resources.append(
        {
            "address": "module.old.aws_instance.bastion",
            "mode": "managed",
            "values": {
                "id": "i-0abc",
                "password": SECRET,
                "user_data": "line\n" * 9,
            },
        }
    )
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"values": {"root_module": {"resources": resources}}}))
    return str(path)


@pytest.fixture
def scanner(monkeypatch):
    output = (JSON / "scan-trivy-wordpress.json").read_text()
    monkeypatch.setattr(security_scan, "pick_scanner", lambda choice: "trivy")
    monkeypatch.setattr(security_scan, "_run", lambda name, path: output)


def _page_data(path):
    text = path.read_text()
    start = text.index("{", text.index("TERRAVISION_DATA ="))
    return json.JSONDecoder().raw_decode(text[start:])[0]


def _matches_schema(review):
    """The file has what the published schema requires, and nothing else."""
    schema = json.loads(SCHEMA.read_text())["properties"]
    assert set(review) <= set(schema)
    finding = schema["findings"]["items"]
    for found in review.get("findings", []):
        assert set(finding["required"]) <= set(found) <= set(finding["properties"])
        assert found["severity"] in finding["properties"]["severity"]["enum"]
    parts = schema["differences"]
    if "differences" in review:
        assert set(review["differences"]) == set(parts["required"])
        for kind in ("changed", "only_in_state"):
            item = parts["properties"][kind]["items"]
            for found in review["differences"][kind]:
                assert set(found) == set(item["required"])


def test_visualise_writes_what_it_found_beside_the_page(scanner, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tv, "preflight_check", lambda *a, **k: None)
    state = _state(tmp_path)
    run = CliRunner().invoke(
        tv.cli,
        ["visualise", "--source", str(WORDPRESS), "--outfile", "wp"]
        + ["--security", "auto", "--state", state],
    )
    assert run.exit_code == 0, run.output
    path = tmp_path / "wp-aws.findings.json"
    assert f"Findings file: {path.resolve()}" in run.output
    review = json.loads(path.read_text())
    _matches_schema(review)
    assert review["source"] == "trivy"
    order = [security_scan.worst_first(f)[0] for f in review["findings"]]
    assert order == sorted(order) and order[0] == 0
    # A service and a task drawn as one Fargate icon per subnet
    drawn = {f["address"]: f["drawn_on"] for f in review["findings"]}
    assert "aws_ecs_cluster.ecs" in drawn["aws_ecs_cluster.this"]

    differences = review["differences"]
    assert differences["changed"] == [
        {
            "address": "aws_ecs_service.this",
            "attribute": "desired_count",
            "plan": 1,
            "deployed": 7,
        }
    ]
    assert differences["only_in_code"] == ["aws_cloudfront_distribution.this"]
    assert differences["only_in_state"] == [
        {
            "address": "module.old.aws_instance.bastion",
            "type": "aws_instance",
            "name": "bastion",
            "deployed": {"id": "i-0abc"},
        }
    ]

    page = tmp_path / "wp-aws.html"
    data = _page_data(page)
    assert data["differences"]["by_node"]["aws_fargate.ecs~1"]["changed"] == 1
    assert data["differences"]["by_node"]["aws_cloudfront_distribution.this"] == {
        "changed": 0,
        "not_deployed": 1,
    }
    # Everything about the resource that is not drawn, secrets hidden
    gone = data["differences"]["only_in_state_values"]
    assert gone["module.old.aws_instance.bastion"]["password"] == "(sensitive)"
    assert SECRET not in page.read_text() + path.read_text()
    assert set(data["exports"]) == {"security", "differences"}
    assert data["export_name"] == "wp-aws"
    assert "'Full List of Findings'" in page.read_text()


def test_a_plain_page_has_no_findings_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tv, "preflight_check", lambda *a, **k: None)
    run = CliRunner().invoke(tv.cli, ["visualise", "--source", str(WORDPRESS)])
    assert run.exit_code == 0, run.output
    assert not list(tmp_path.glob("*.findings.json"))
    assert _page_data(next(tmp_path.glob("*.html")))["exports"] == {}


def test_the_mcp_result_has_the_findings_up_to_a_limit(scanner, tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_service, "_OUTPUT_DIR", tmp_path, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(review_findings, "RESULT_LIMIT", 5)
    result = mcp_service.run_interactive_html(
        source=str(WORDPRESS),
        outfile="wp",
        security="auto",
        statefile=_state(tmp_path),
    )
    saved = json.loads(Path(result["findings_path"]).read_text())
    assert result["findings"] == saved["findings"][:5]
    assert result["findings_total"] == len(saved["findings"]) > 5
    assert result["differences"]["changed_total"] == 1
    assert result["differences"]["only_in_code"] == ["aws_cloudfront_distribution.this"]
    assert "list of actions" in result["next_step"]
    assert SECRET not in json.dumps(result)


def test_asked_for_and_nothing_found_is_not_the_same_as_not_asked():
    clean = {"security_findings": {"scanner": "trivy", "by_address": {}}}
    review = review_findings.collect(clean)
    assert review["findings"] == [] and "differences" not in review
    assert "0 from trivy" in review_findings.exports(review)["security"]["md"]
    assert not mcp_service._has_results(review)
    assert review_findings.collect({}) is None
    assert review_findings.exports(None) == {}


def _exported(title, link="https://example.com/x"):
    finding = {"id": "X_1", "title": title, "severity": "HIGH", "link": link}
    found = {"scanner": "trivy", "by_address": {'aws_a.b["=k"]': [finding]}}
    return review_findings.exports(
        review_findings.collect({"security_findings": found})
    )["security"]


def test_exports_cannot_be_broken_by_a_finding():
    saved = _exported('=HYPERLINK("http://x")\n| [a](b) <img>')
    rows = list(csv.reader(io.StringIO(saved["csv"])))
    assert rows[0] == ["Severity", "Resource", "ID", "Finding", "Link"]
    assert len(rows) == 2 and rows[1][3].startswith("'=HYPERLINK")
    line = [l for l in saved["md"].splitlines() if l.startswith("- [ ]")]
    assert len(line) == 1 and r"\[a\](b) \<img\>" in line[0]
    assert r"([X\_1](https://example.com/x))" in line[0]
    assert "javascript:" not in _exported("t", "javascript:alert(1)")["md"]


@pytest.mark.parametrize(
    "planned, deployed, found",
    [
        ({"a": 1}, {"a": 2}, [("a", 1, 2)]),
        # The state writes some values as text, and JSON in its own way
        ({"a": 443, "b": True}, {"a": "443", "b": "true"}, []),
        ({"p": '{"x": [1]}'}, {"p": '{ "x":[1] }'}, []),
        ({"p": '{"x": 1}'}, {"p": '{"x": 2}'}, [("p.x", 1, 2)]),
        # A setting turned off that the code turns on
        ({"multi_az": True}, {"multi_az": False}, [("multi_az", True, False)]),
        # Left open by the plan, or added by the provider
        ({"a": None, "b": "", "c": []}, {"a": 1, "b": 2, "c": [3], "d": 4}, []),
        # Hidden on either side
        ({"a": "(sensitive)", "b": 1}, {"a": "x", "b": "(sensitive)"}, []),
        # The same items in another order, and one of them changed
        ({"l": ["a", "b"]}, {"l": ["b", "a"]}, []),
        (
            {"l": [{"n": 1, "v": 1}, {"n": 2, "v": 2}]},
            {"l": [{"n": 2, "v": 9}, {"n": 1, "v": 1}]},
            [("l[1].v", 2, 9)],
        ),
        ({"l": [1, 2]}, {"l": [3, 4]}, [("l", [1, 2], [3, 4])]),
        ({"l": [1]}, {"l": [1, 2]}, [("l", [1], [1, 2])]),
        ({"l": [1]}, {}, [("l", [1], None)]),
    ],
)
def test_only_real_differences_are_reported(planned, deployed, found):
    assert list(state_differences.differences(planned, deployed)) == found


def test_values_known_only_after_apply_are_not_settings():
    """TerraVision fills them in as True, like a setting that is on."""
    change = {
        "after": {"on": True, "id": True, "rule": [{"on": True, "arn": True}]},
        "after_unknown": {"id": True, "rule": [{"arn": True}]},
        "after_sensitive": {},
    }
    gone = {"address": "aws_x.gone", "change": {"after": None}}
    data = {"address": "data.aws_x.d", "mode": "data", "change": {"after": {}}}
    planned = state_differences.planned_values(
        {
            "plandata": {
                "resource_changes": [
                    {"address": "aws_x.y", "change": change},
                    gone,
                    data,
                ]
            }
        }
    )
    assert planned == {
        "aws_x.y": {"on": True, "id": None, "rule": [{"on": True, "arn": None}]}
    }


@pytest.mark.parametrize(
    "value, text",
    [
        (7, 7),
        (None, None),
        ([1, "a"], '[1, "a"]'),
        ("postgres://app:pw@db/x", "postgres://(sensitive)@db/x"),
        ("a\nb", "(3 characters, see the resource's details)"),
        ("x" * 301, "(301 characters, see the resource's details)"),
    ],
)
def test_values_are_shown_short_and_without_logins(value, text):
    assert state_differences.shown(value) == text


def test_secrets_inside_json_text_and_named_pairs_are_hidden():
    containers = [
        {"name": "web", "environment": [{"name": "DB_PASSWORD", "value": SECRET}]}
    ]
    hidden = redact({"container_definitions": json.dumps(containers)}, {})
    assert SECRET not in hidden["container_definitions"]
    assert "DB_PASSWORD" in hidden["container_definitions"]
    # Text without a secret keeps its own spacing
    assert redact('{"a":  1}', {}) == '{"a":  1}'
    assert redact("{not json}", {}) == "{not json}"


def test_findings_on_a_merged_icon_are_worst_first():
    low = {"id": "B", "severity": "LOW"}
    critical = {"id": "A", "severity": "CRITICAL"}
    node = "aws_cloudwatch_log_group.cloudwatch"
    by_node = html_renderer._findings_by_drawn_node(
        {"aws_x.a": [low], "aws_x.b": [critical]},
        {"aws_x.a": [node], "aws_x.b": [node]},
    )
    assert by_node == {node: [critical, low]}


def test_the_command_line_counts_the_differences(tmp_path):
    tfdata = json.loads(WORDPRESS.read_text())
    messages = state_reader.attach_state(tfdata, _state(tmp_path))
    assert "Deployed values that differ from the code: 1 on 1 resource(s)" in messages
