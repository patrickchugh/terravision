"""Matching source blocks to plan addresses, override files and replays."""

from pathlib import Path

import pytest

import modules.fileparser as fileparser
from modules.interpreter import find_resource_in_all_resource, parse_resource_node

ROOT = Path(__file__).resolve().parent.parent
LOG_GROUP = "aws_cloudwatch_log_group"


def _find(node, all_resource, sources=None):
    resource_type, name = parse_resource_node(node)
    item, key = find_resource_in_all_resource(
        resource_type,
        name.split("[")[0],
        node,
        {"all_resource": all_resource, "module_source_dict": sources or {}},
    )
    return item and item[resource_type][key]


@pytest.mark.parametrize("name", ["runtime", "trigger", "action"])
def test_each_resource_gets_its_own_block(name):
    """Not that of the first resource of its type in the module (#359)."""
    blocks = [
        {LOG_GROUP: {f"module.m.{LOG_GROUP}.{n}": {"name": n}}}
        for n in ("runtime", "trigger", "action")
    ]
    assert _find(f"module.m.{LOG_GROUP}.{name}[0]~1", {"m.tf": blocks}) == {
        "name": name
    }


def test_a_name_that_starts_with_another_is_not_mistaken_for_it():
    blocks = [
        {"aws_s3_bucket": {"log": {"n": 1}}},
        {"aws_s3_bucket": {"logs": {"n": 2}}},
    ]
    assert _find("aws_s3_bucket.logs", {"main.tf": blocks}) == {"n": 2}


def test_a_resource_with_no_block_gets_none():
    blocks = [{"aws_s3_bucket": {"module.m.aws_s3_bucket.a": {"n": 1}}}]
    assert _find("module.m.aws_s3_bucket.b", {"m.tf": blocks}) is None


def test_nested_and_remote_modules():
    nested = {"q.tf": [{"aws_sqs_queue": {"module.inner.aws_sqs_queue.q": {"n": 1}}}]}
    assert _find("module.outer.module.inner.aws_sqs_queue.q", nested) == {"n": 1}
    remote = {
        "/tmp/;one;repo/main.tf": [{"aws_s3_bucket": {"this": {"n": 1}}}],
        "/tmp/;two;repo/main.tf": [{"aws_s3_bucket": {"this": {"n": 2}}}],
    }
    assert _find("module.two.aws_s3_bucket.this", remote) == {"n": 2}


@pytest.mark.parametrize(
    "name, expected",
    [
        ("override.tf", True),
        ("module_override.tf", True),
        ("main.tf", False),
        ("module-override.tf", False),
        ("overrides.tf", False),
    ],
)
def test_override_file_names_are_terraforms(name, expected):
    assert fileparser.is_override_file(f"/x/{name}") is expected


def test_override_files_are_merged_before_modules_are_resolved(tmp_path):
    """The source in the original block may be a placeholder (#311)."""
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "main.tf").write_text(
        'resource "aws_s3_bucket" "b" {\n  bucket = "x"\n}\n'
    )
    (tmp_path / "main.tf").write_text(
        'module "abc" {\n  source = "PLACEHOLDER"\n  size = 1\n}\n'
        'resource "aws_instance" "web" {\n  ami = "a"\n  instance_type = "small"\n}\n'
        'locals {\n  env = "dev"\n  team = "t"\n}\n'
    )
    (tmp_path / "a_override.tf").write_text(
        'module "abc" {\n  source = "./wrong"\n}\nlocals {\n  env = "prod"\n}\n'
    )
    (tmp_path / "b_override.tf").write_text(
        'module "abc" {\n  source = "./real"\n}\n'
        'resource "aws_instance" "web" {\n  instance_type = "large"\n}\n'
    )
    files = [str(p) for p in sorted(tmp_path.glob("*.tf"))]
    tfdata = fileparser.iterative_parse(
        files, {}, fileparser.EXTRACT, {}, str(tmp_path / "none"), str(tmp_path)
    )
    main = str(tmp_path / "main.tf")
    assert tfdata["module_source_dict"] == {"abc": str(tmp_path / "real")}
    assert tfdata["all_module"][main] == [{"abc": {"source": "./real", "size": 1}}]
    assert tfdata["all_resource"][main] == [
        {"aws_instance": {"web": {"ami": "a", "instance_type": "large"}}}
    ]
    assert tfdata["all_locals"][main] == [{"env": "prod", "team": "t"}]
    assert str(tmp_path / "real" / "main.tf") in tfdata["all_resource"]
    assert not any(fileparser.is_override_file(f) for f in tfdata["all_resource"])


def test_annotate_applies_to_a_replay(tmp_path):
    """--annotate was ignored when --source is a tfdata.json (#375)."""
    from terravision.terravision import compile_tfdata

    notes = tmp_path / "notes.yml"
    notes.write_text("format: 0.2\ntitle: My title\n")
    replay = ROOT / "tests" / "json" / "dynamodb-streams-lambda-tfdata.json"
    tfdata = compile_tfdata(str(replay), [], "default", False, str(notes))
    assert tfdata["annotations"]["title"] == "My title"
