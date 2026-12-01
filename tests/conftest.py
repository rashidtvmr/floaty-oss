"""Session test-environment contract.

The suites build directories and files that the product's filesystem trust
checks later validate (owner, type, and mode). A permissive ambient umask
(such as this host's default ``002``) leaves fixture entries group-writable,
so those checks refuse them and the suite fails for reasons unrelated to the
code under test. Pin ``022`` for the whole session instead of inheriting the
host's umask. Product robustness under a restrictive umask stays covered by
the guard's dedicated umask helper subprocess, which sets its own umask.

The suite also requires a trusted temporary directory chain (root-owned
sticky such as ``/tmp``, or a user-owned tree without group/other write
bits). The product's trust checks refuse runtime roots under a
group-writable ``TMPDIR`` on purpose; tests cannot construct trusted state
there, so point ``TMPDIR`` at a trusted directory instead of expecting the
checks to bend.
"""

import os

import pytest


@pytest.fixture(scope="session", autouse=True)
def pinned_umask():
    previous = os.umask(0o022)
    yield
    os.umask(previous)
