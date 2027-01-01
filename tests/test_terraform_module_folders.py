"""Modules Terraform downloaded are read where they are, siblings included."""

import json
import os
from pathlib import Path

import pytest

import modules.fileparser as fileparser
import modules.gitlibs as gitlibs

SOURCE = "git::https://github.com/example/repo.git//modules/vm"


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project after terraform init, with TerraVision's downloads forbidden."""
    cache = tmp_path / "cache"
    cache.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setattr(gitlibs, "MODULE_DIR", str(cache))
    monkeypatch.setattr(fileparser.temp_dir, "name", str(run))
    monkeypatch.delenv("TF_DATA_DIR", raising=False)

    def no_network(*args, **kwargs):
        raise AssertionError("looked the module up online")

    monkeypatch.setattr(gitlibs.requests, "get", no_network)
    monkeypatch.setattr(gitlibs, "_clone_full_repo", no_network)

    root = tmp_path / "project"
    files = {
        "main.tf": f'module "abc" {{\n  source = "{SOURCE}"\n}}\n'
        'module "inner" {\n  source = "example/other/aws"\n}\n',
        "abc/modules/vm/main.tf": 'module "ip" {\n  source = "../public_ip"\n}\n'
        'module "inner" {\n  source = "example/inner/aws"\n}\n',
        "abc/modules/public_ip/main.tf": 'resource "aws_eip" "sibling" {}\n',
        "abc.inner/main.tf": 'resource "aws_sqs_queue" "nested" {}\n',
        "inner/main.tf": 'resource "aws_sns_topic" "top" {}\n',
    }
    downloads = root / ".terraform" / "modules"
    for name, text in files.items():
        path = (root if name == "main.tf" else downloads) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    folders = {
        "abc": "abc/modules/vm",
        "abc.ip": "abc/modules/public_ip",
        "abc.inner": "abc.inner",
        "inner": "inner",
    }
    modules = [
        {"Key": key, "Source": "", "Dir": f".terraform/modules/{folder}"}
        for key, folder in folders.items()
    ]
    (downloads / "modules.json").write_text(json.dumps({"Modules": modules}))
    return root


def _parse(root):
    return fileparser.iterative_parse(
        [str(root / "main.tf")], {}, ["resource", "module"], {}, "/none", str(root)
    )


def _resources(tfdata):
    return {
        name: path
        for path, blocks in tfdata["all_resource"].items()
        for block in blocks
        for named in block.values()
        for name in named
    }


def test_siblings_and_nested_modules_come_from_terraforms_copy(project):
    """A sibling called with ../ (#383), and two modules both named inner."""
    found = _resources(_parse(project))
    assert set(found) == {"sibling", "nested", "top"}
    assert ";abc;" in found["sibling"]
    assert ";inner;" in found["nested"] and ";inner;" in found["top"]
    assert os.listdir(gitlibs.MODULE_DIR) == []


def test_a_cached_copy_from_an_older_version_is_not_used(project):
    """It may hold the module's own folder only."""
    name = "git__https___github.com_example_repo.git;abc;"
    old = Path(gitlibs.MODULE_DIR) / name / "modules" / "vm"
    old.mkdir(parents=True)
    (old / "main.tf").write_text('resource "aws_eip" "stale" {}\n')
    assert "stale" not in _resources(_parse(project))


@pytest.mark.parametrize("links", [True, False])
def test_a_second_run_reads_the_current_files(project, monkeypatch, links):
    """Also where links are not allowed and the package is copied."""
    if not links:

        def refuse(*args, **kwargs):
            raise OSError("A required privilege is not held by the client")

        monkeypatch.setattr(gitlibs.os, "symlink", refuse)
    _parse(project)
    sibling = project / ".terraform/modules/abc/modules/public_ip/main.tf"
    sibling.write_text('resource "aws_eip" "changed" {}\n')
    found = _resources(_parse(project))
    assert "changed" in found and "sibling" not in found
    assert sibling.exists()
