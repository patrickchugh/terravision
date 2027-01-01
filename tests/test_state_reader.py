"""Deployed values from a Terraform state in the interactive HTML (issue #316)."""

import json
import subprocess
from pathlib import Path

import pytest

from modules import state_reader

ROOT = Path(__file__).resolve().parents[1]
SECRET = "hunter2-do-not-show"


def _write(tmp_path, data, name="state.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return str(path)


def test_show_json_state_with_sensitive_values(tmp_path):
    path = _write(
        tmp_path,
        {
            "format_version": "1.0",
            "values": {
                "root_module": {
                    "resources": [
                        {
                            "address": "aws_db_instance.main",
                            "mode": "managed",
                            "values": {
                                "endpoint": "db.example.internal:5432",
                                "password": SECRET,
                                "tags": {"team": "data"},
                            },
                            "sensitive_values": {"password": True},
                        },
                        {
                            "address": "data.aws_caller_identity.me",
                            "mode": "data",
                            "values": {"account_id": "123456789012"},
                        },
                    ],
                    "child_modules": [
                        {
                            "resources": [
                                {
                                    "address": 'module.app["web"].aws_s3_bucket.site',
                                    "mode": "managed",
                                    "values": {"arn": "arn:aws:s3:::site"},
                                }
                            ]
                        }
                    ],
                }
            },
        },
    )
    state = state_reader.load_state(path)
    assert set(state) == {
        "aws_db_instance.main",
        'module.app["web"].aws_s3_bucket.site',
    }
    assert state["aws_db_instance.main"]["password"] == state_reader.REDACTED
    assert state["aws_db_instance.main"]["endpoint"] == "db.example.internal:5432"
    assert state["aws_db_instance.main"]["tags"] == {"team": "data"}


def test_raw_state_with_keys_modules_and_sensitive_paths(tmp_path):
    path = _write(
        tmp_path,
        {
            "version": 4,
            "resources": [
                {
                    "mode": "managed",
                    "type": "aws_instance",
                    "name": "web",
                    "instances": [
                        {"index_key": 0, "attributes": {"id": "i-0"}},
                        {"index_key": 1, "attributes": {"id": "i-1"}},
                    ],
                },
                {
                    "module": "module.db",
                    "mode": "managed",
                    "type": "aws_rds_cluster",
                    "name": "main",
                    "instances": [
                        {
                            "attributes": {
                                "endpoint": "cluster.example",
                                "master_password": SECRET,
                                "nested": {"value": SECRET},
                            },
                            "sensitive_attributes": [
                                [
                                    {"type": "get_attr", "value": "nested"},
                                    {"type": "get_attr", "value": "value"},
                                ]
                            ],
                        }
                    ],
                },
                {
                    "mode": "managed",
                    "type": "tls_private_key",
                    "name": "k",
                    "instances": [
                        {
                            "index_key": "ssh",
                            "attributes": {
                                "public": "-----BEGIN RSA PRIVATE KEY-----\nabc"
                            },
                        }
                    ],
                },
            ],
        },
    )
    state = state_reader.load_state(path)
    assert state["aws_instance.web[1]"]["id"] == "i-1"
    cluster = state["module.db.aws_rds_cluster.main"]
    assert cluster["endpoint"] == "cluster.example"
    assert cluster["master_password"] == state_reader.REDACTED
    assert cluster["nested"]["value"] == state_reader.REDACTED
    assert state['tls_private_key.k["ssh"]']["public"] == state_reader.REDACTED
    assert SECRET not in json.dumps(state)


def test_a_plan_is_refused_with_advice(tmp_path):
    path = _write(tmp_path, {"resource_changes": [], "planned_values": {}})
    with pytest.raises(state_reader.StateError, match="is a plan"):
        state_reader.load_state(path)


def test_drift_lists_both_ways():
    tfdata = {
        "original_metadata": {
            "aws_s3_bucket.a": {},
            "aws_s3_bucket.new": {},
            "aws_az.zone_a": {},
            "tv_aws_internet.internet": {},
        }
    }
    state = {"aws_s3_bucket.a": {"arn": "x"}, "aws_s3_bucket.gone": {"arn": "y"}}
    deployed, only_state, only_code = state_reader.match_to_diagram(state, tfdata)
    assert deployed == {"aws_s3_bucket.a": {"arn": "x"}}
    assert only_state == ["aws_s3_bucket.gone"]
    assert only_code == ["aws_s3_bucket.new"]


def test_visualise_puts_deployed_values_in_the_page(tmp_path):
    replay = ROOT / "tests" / "json" / "agentcore-tfdata.json"
    planned = json.loads(replay.read_text())["original_metadata"]
    address = "aws_dynamodb_table.sessions"
    assert address in planned
    state = {
        "version": 4,
        "resources": [
            {
                "mode": "managed",
                "type": "aws_dynamodb_table",
                "name": "sessions",
                "instances": [
                    {
                        "attributes": {
                            "arn": "arn:aws:dynamodb:eu-west-1:123456789012:table/agent-sessions",
                            "stream_arn": "arn:aws:dynamodb:eu-west-1:123456789012:table/x/stream/1",
                            "secret_token": SECRET,
                        }
                    }
                ],
            }
        ],
    }
    path = _write(tmp_path, state)
    result = subprocess.run(
        [
            str(ROOT / "terravision" / "terravision.py"),
            "visualise",
            "--source",
            str(replay),
            "--outfile",
            "page",
            "--state",
            path,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "deployed values for 1 resource" in result.stdout
    assert "In the code but not deployed" in result.stdout
    page = next(tmp_path.glob("page*.html")).read_text()
    assert "table/agent-sessions" in page
    assert SECRET not in page


def test_counted_copies_match_their_state_addresses():
    """TerraVision's aws_subnet.a[0]~1 is the state's aws_subnet.a[0]."""
    tfdata = {
        "original_metadata": {
            "aws_subnet.private[0]~1": {},
            "aws_subnet.private[1]~2": {},
            "aws_lambda_function.api": {},
        }
    }
    state = {
        "aws_subnet.private[0]": {"id": "subnet-a"},
        "aws_lambda_function.api": {"arn": "x"},
    }
    deployed, only_state, only_code = state_reader.match_to_diagram(state, tfdata)
    assert deployed == {
        "aws_subnet.private[0]~1": {"id": "subnet-a"},
        "aws_lambda_function.api": {"arn": "x"},
    }
    assert only_state == []
    assert only_code == ["aws_subnet.private[1]"]


def test_every_counted_resource_in_a_replay_finds_its_state():
    replay = ROOT / "tests" / "json" / "eks-basic-tfdata.json"
    tfdata = json.loads(replay.read_text())
    counted = [k for k in tfdata["original_metadata"] if "~" in k]
    assert counted
    state = {k.split("~")[0]: {"id": k} for k in tfdata["original_metadata"]}
    deployed, only_state, _ = state_reader.match_to_diagram(state, tfdata)
    assert set(counted) <= set(deployed)
    assert only_state == []


@pytest.mark.parametrize(
    "value, mask, shown",
    [
        ({"a": SECRET, "b": "ok"}, True, "(sensitive)"),
        ({"a": SECRET, "b": "ok"}, {"a": True}, {"a": "(sensitive)", "b": "ok"}),
        # A list's mask may be shorter than the list, or keyed by index
        ([SECRET, "ok", "ok"], [True], ["(sensitive)", "ok", "ok"]),
        (["ok", {"v": SECRET}], {"1": {"v": True}}, ["ok", {"v": "(sensitive)"}]),
        # Named like a secret: hidden at any depth, whatever its type
        ({"x": [{"db_Password": 5}]}, False, {"x": [{"db_Password": "(sensitive)"}]}),
        ({"tokens": [SECRET, {"id": SECRET}]}, False, {"tokens": "(sensitive)"}),
        # ... unless it is unset, which is worth knowing
        ({"password": None, "secret": ""}, {}, {"password": None, "secret": ""}),
        ({"password": None}, {"password": True}, {"password": "(sensitive)"}),
        (["-----BEGIN RSA PRIVATE KEY-----\n" + SECRET], [], ["(sensitive)"]),
        # A mask of the wrong shape hides nothing extra and does not fail
        ({"a": 1}, [True], {"a": 1}),
        ([1], None, [1]),
    ],
)
def test_redaction_of_awkward_values(value, mask, shown):
    assert state_reader._redact(value, mask) == shown


@pytest.mark.parametrize("fails", [True, False])
def test_visualise_shows_state_messages_or_stops(monkeypatch, tmp_path, fails):
    from click.testing import CliRunner

    from terravision import terravision as tv

    def attach(tfdata, statefile):
        if fails:
            raise state_reader.StateError("no such state")
        return [f"values from {statefile}"]

    drawn = []
    monkeypatch.setattr(tv, "preflight_check", lambda *a, **k: None)
    monkeypatch.setattr(
        tv,
        "_safe_compile_tfdata",
        lambda *a, **k: {"provider_detection": {"primary_provider": "gcp"}},
    )
    monkeypatch.setattr(tv.state_reader, "attach_state", attach)
    monkeypatch.setattr(
        tv.html_renderer, "render_html", lambda *args: drawn.append(args[2])
    )
    result = CliRunner().invoke(tv.cli, ["visualise", "--state", "s.json"])
    if fails:
        assert result.exit_code == 1 and "ERROR: no such state" in result.output
        assert drawn == []
    else:
        assert result.exit_code == 0 and "values from s.json" in result.output
        assert drawn == ["architecture-gcp"]


def _attribute(name):
    return {"type": "get_attr", "value": name}


def _index(value):
    kind = "number" if isinstance(value, int) else "string"
    return {"type": "index", "value": {"value": value, "type": kind}}


@pytest.mark.parametrize(
    "paths,attributes,shown",
    [
        (
            [[_attribute("triggers"), _index("conn")]],
            {"triggers": {"conn": SECRET, "ok": "plain"}},
            {"triggers": {"conn": "(sensitive)", "ok": "plain"}},
        ),
        (
            [[_attribute("rules"), _index(1), _attribute("text")]],
            {"rules": [{"text": "plain"}, {"text": SECRET}]},
            {"rules": [{"text": "plain"}, {"text": "(sensitive)"}]},
        ),
        # An attribute that takes any type is stored beside its type
        (
            [[_attribute("input"), _index("text")]],
            {"input": {"value": {"text": SECRET}, "type": ["object", {}]}},
            {"input": {"value": {"text": "(sensitive)"}, "type": ["object", {}]}},
        ),
        # A step that cannot be read hides everything from there on
        (
            [[_attribute("rules"), {"type": "index", "value": {"value": None}}]],
            {"rules": [SECRET], "ok": "plain"},
            {"rules": "(sensitive)", "ok": "plain"},
        ),
        # The whole attribute and a part of it, in either order
        (
            [[_attribute("tags")], [_attribute("tags"), _index("a")]],
            {"tags": {"a": SECRET, "b": SECRET}},
            {"tags": "(sensitive)"},
        ),
        (
            [[_attribute("tags"), _index("a")], [_attribute("tags")]],
            {"tags": {"a": SECRET, "b": SECRET}},
            {"tags": "(sensitive)"},
        ),
    ],
)
def test_raw_state_hides_values_inside_maps_and_lists(paths, attributes, shown):
    resource = {
        "mode": "managed",
        "type": "null_resource",
        "name": "x",
        "instances": [{"attributes": attributes, "sensitive_attributes": paths}],
    }
    assert dict(state_reader._from_raw_state([resource])) == {"null_resource.x": shown}
