"""Shared pytest setup."""

import os
import sys
from pathlib import Path

# Always test the code next to these tests. The installed package can point at
# another checkout: in a git worktree, tests then ran the main checkout's code
# against this folder's files, and icon tests failed (issue #371). The
# variable covers tests that start the CLI as a separate process.
ROOT = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, ROOT)
os.environ["PYTHONPATH"] = os.pathsep.join(
    p for p in (ROOT, os.environ.get("PYTHONPATH")) if p
)


def pytest_addoption(parser):
    parser.addoption(
        "--snapshot-update",
        action="store_true",
        default=False,
        help="Update expected JSON snapshots with actual output instead of asserting",
    )
