"""Saved copies of repositories: current when online, still usable offline."""

import os
import socket
import subprocess
import time

import pytest

import modules.gitlibs as gitlibs

REPO = "https://github.com/example/infra"
REGISTRY = "example/thing/aws"


def _git(folder, *args):
    # The commit hook runs these tests with GIT_DIR naming TerraVision's own
    # repository, which git would use instead of the folder
    gitlibs._leave_calling_repository()
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=folder,
        check=True,
        capture_output=True,
    )


def _commit(folder, text):
    (folder / "main.tf").write_text(text)
    _git(folder, "add", ".")
    _git(folder, "commit", "-m", text)


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """A repository that git reaches under a github.com address."""
    repo = tmp_path / "remote"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _commit(repo, "one")
    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(gitlibs, "MODULE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(gitlibs, "CHECK_SECONDS", 2)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", REPO)
    _point_at(monkeypatch, str(repo))
    return repo


def _point_at(monkeypatch, address):
    """Send git to *address* whenever it is asked for REPO."""
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{address}.insteadOf")


def _read(tmp_path, source=REPO, module="main", version=""):
    """What one run of TerraVision reads from the source."""
    gitlibs.start_run()
    folder = gitlibs.clone_files(source, str(tmp_path / "run"), module, version)
    with open(os.path.join(folder, "main.tf")) as file:
        return file.read()


def _no_downloads(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("downloaded the whole repository again")

    monkeypatch.setattr(gitlibs, "_clone_full_repo", refuse)


@pytest.fixture
def silent_server():
    """Accepts connections and never answers, as some firewalls do."""
    with socket.create_server(("127.0.0.1", 0), backlog=20) as server:
        yield f"http://127.0.0.1:{server.getsockname()[1]}/x"


def test_an_unchanged_repository_is_not_downloaded_again(tmp_path, remote, monkeypatch):
    assert _read(tmp_path) == "one"
    _no_downloads(monkeypatch)
    assert _read(tmp_path) == "one"


def test_new_commits_are_fetched_into_the_saved_copy(tmp_path, remote, monkeypatch):
    assert _read(tmp_path) == "one"
    _commit(remote, "two")
    _no_downloads(monkeypatch)
    assert _read(tmp_path) == "two"


@pytest.mark.parametrize("ref", ["release", "v1"])
def test_a_moved_branch_or_tag_is_followed(tmp_path, remote, ref):
    make = ["branch"] if ref == "release" else ["tag", "-a", "-m", "x"]
    _git(remote, *make, ref)
    source = f"{REPO}?ref={ref}"
    assert _read(tmp_path, source) == "one"
    _commit(remote, "two")
    assert _read(tmp_path, source) == "one"
    _git(remote, *make, "-f", ref)
    assert _read(tmp_path, source) == "two"


def test_offline_the_saved_copy_is_used(tmp_path, remote, monkeypatch, capsys):
    assert _read(tmp_path) == "one"
    _point_at(monkeypatch, "http://127.0.0.1:1/x")
    assert _read(tmp_path) == "one"
    assert "may be out of date" in capsys.readouterr().out


def test_a_network_that_never_answers_is_waited_for_once(
    tmp_path, remote, monkeypatch, silent_server
):
    modules = ["main", "a", "b", "c"]
    for module in modules:
        assert _read(tmp_path, f"{REPO}?ref=main", module) == "one"
    _point_at(monkeypatch, silent_server)
    gitlibs.start_run()
    start = time.monotonic()
    for number, module in enumerate(modules):
        folder = gitlibs.clone_files(f"{REPO}?ref=main", "", module)
        assert os.path.isfile(os.path.join(folder, "main.tf"))
        # Another repository of the same host is not waited for either
        assert gitlibs._remote_commit(f"{REPO}{number}", "") == ""
    assert time.monotonic() - start < 2 * gitlibs.CHECK_SECONDS


def test_a_failed_update_keeps_the_saved_copy(tmp_path, remote, monkeypatch):
    assert _read(tmp_path) == "one"
    monkeypatch.setattr(gitlibs, "_remote_commit", lambda url, ref: "f" * 40)
    _point_at(monkeypatch, "http://127.0.0.1:1/x")
    assert _read(tmp_path) == "one"


def test_an_incomplete_copy_from_an_older_version_is_replaced(tmp_path, remote):
    """Older versions saved only the module's own folder (#383)."""
    name = REPO.replace("/", "_").replace(":", "_") + ";main;"
    old = tmp_path / "cache" / name
    old.mkdir()
    (old / "main.tf").write_text("old")
    assert _read(tmp_path) == "one"


def test_a_rerun_reads_the_same_folder_as_the_first_run(tmp_path, remote):
    """Also when the repository has a folder named like the module."""
    (remote / "vpc").mkdir()
    (remote / "vpc" / "main.tf").write_text("not the module")
    _commit(remote, "two")
    assert _read(tmp_path, module="vpc") == "two"
    assert _read(tmp_path, module="vpc") == "two"


def _registry(monkeypatch, tag):
    monkeypatch.setattr(gitlibs, "_registry_answers", lambda source: True)
    monkeypatch.setattr(
        gitlibs, "_handle_registry_url", lambda source, version="": (REPO, "", tag)
    )


@pytest.mark.parametrize("hangs", [True, False])
def test_a_saved_registry_module_works_offline(tmp_path, remote, monkeypatch, hangs):
    _git(remote, "tag", "v1")
    with monkeypatch.context() as online:
        _registry(online, "v1")
        assert _read(tmp_path, REGISTRY, "m") == "one"

    def offline(*args, **kwargs):
        if hangs:
            time.sleep(30)
        raise gitlibs.requests.ConnectionError("offline")

    monkeypatch.setattr(gitlibs.requests, "get", offline)
    start = time.monotonic()
    assert _read(tmp_path, REGISTRY, "m") == "one"
    assert time.monotonic() - start < 2 * gitlibs.CHECK_SECONDS


def test_a_new_version_of_a_registry_module_is_fetched(tmp_path, remote, monkeypatch):
    _git(remote, "tag", "v1")
    _registry(monkeypatch, "v1")
    assert _read(tmp_path, REGISTRY, "m", "1.0") == "one"
    _commit(remote, "two")
    _git(remote, "tag", "v2")
    _registry(monkeypatch, "v2")
    assert _read(tmp_path, REGISTRY, "m", "2.0") == "two"


def test_in_a_git_hook_the_users_repository_is_left_alone(
    tmp_path, remote, monkeypatch
):
    """Git tells its hooks to work on the repository being committed to."""
    user = tmp_path / "user"
    user.mkdir()
    _git(user, "init", "-b", "main")
    _commit(user, "mine")
    before = {
        name: (user / ".git" / name).read_bytes()
        for name in ("index", "config", "HEAD", "refs/heads/main")
    }

    def read_in_hook():
        monkeypatch.setenv("GIT_DIR", str(user / ".git"))
        monkeypatch.setenv("GIT_INDEX_FILE", str(user / ".git" / "index"))
        return _read(tmp_path)

    assert read_in_hook() == "one"
    _commit(remote, "two")
    assert read_in_hook() == "two"
    assert (user / "main.tf").read_text() == "mine"
    for name, content in before.items():
        assert (user / ".git" / name).read_bytes() == content
