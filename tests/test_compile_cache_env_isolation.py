# Copyright (C) 2024-2026 jango_blockchained
#
# This file is part of pynescript.
#
# pynescript is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# pynescript is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with pynescript.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Regression: the suite must isolate compile-cache env from a developer's ``.env``.

``backend.app`` calls ``load_dotenv`` at import (pytest collection) time, so a
repo ``.env`` with ``PYNE_COMPILE_CACHE_DIR=/data/compile-cache`` (the Docker
path, unwritable on a host checkout) leaks into every later test. The autouse
``_isolate_compile_cache_env`` fixture in ``conftest.py`` forces a writable
directory so compile tests never fall back to the restricted exec path.

The subprocess case is the failing-before regression: it starts with the leaked
unwritable path, imports ``backend.app``, then runs the writable-dir check in a
fresh pytest process.
"""

from __future__ import annotations

import os
import subprocess
import sys

from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[1]
_UNWRITABLE = "/data/compile-cache"


def test_effective_compile_cache_dir_is_writable() -> None:
    """The suite must expose a creatable, writable disk compile-cache dir."""
    from pynescript.compiler.engine import ensure_compile_cache_dir

    root = ensure_compile_cache_dir()
    assert root is not None, "compile cache dir is not creatable (leaked .env path?)"
    assert root.is_dir()
    assert os.access(root, os.W_OK)


def test_suite_isolates_compile_cache_from_dotenv_leak() -> None:
    """A leaked unwritable cache dir must not reach test bodies.

    Simulates the collection-time leak in a child process: the environment
    carries the unwritable Docker path and the child imports ``backend.app``
    (which loads ``.env``) before pytest runs the check above.
    """
    node = f"{Path(__file__).resolve()}::test_effective_compile_cache_dir_is_writable"
    code = (
        "import backend.app;"
        "import pytest, sys;"
        f"sys.exit(pytest.main([{node!r}, '-q', '--no-header', '-p', 'no:cacheprovider']))"
    )
    env = dict(os.environ)
    env["PYNE_COMPILE_CACHE_DIR"] = _UNWRITABLE
    env["PYTHONPATH"] = str(_REPO_ROOT / "src")
    env.setdefault("STORE_BACKEND", "json")
    result = subprocess.run(  # noqa: S603 — sys.executable + repo-local test node, no shell
        [sys.executable, "-c", code],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
