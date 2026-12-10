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

"""Pytest configuration for the pynescript test suite.

Provides optional ``--example-scripts-dir`` and parametrizes
``pinescript_filepath`` for corpus-style parse/unparse tests.
"""

from __future__ import annotations

import os

from pathlib import Path

import pytest

from pytest import Metafunc
from pytest import MonkeyPatch
from pytest import Parser
from pytest import TempPathFactory


# ``backend.app`` loads a developer's ``.env`` at import time (override=False).
# Pin the store backend before that happens so a local ``STORE_BACKEND=redis``
# cannot leak into the suite and turn key validation into a network call.
# Tests that exercise sqlite/redis override this with ``monkeypatch.setenv``.
os.environ.setdefault("STORE_BACKEND", "json")


@pytest.fixture(scope="session")
def _compile_cache_root(tmp_path_factory: TempPathFactory) -> Path:
    """Session-scoped writable root for the disk compile cache."""
    return tmp_path_factory.mktemp("compile-cache")


@pytest.fixture(autouse=True)
def _isolate_compile_cache_env(_compile_cache_root: Path, monkeypatch: MonkeyPatch) -> None:
    """Keep the suite independent of a developer's ``.env`` compile-cache settings.

    ``backend.app`` calls ``load_dotenv`` at import (collection) time, so a repo
    ``.env`` with ``PYNE_COMPILE_CACHE_DIR=/data/compile-cache`` (the Docker path,
    unwritable on a host checkout) otherwise leaks into every later test and
    forces the restricted exec path. Force a writable directory per test and pin
    the engine's documented defaults; ``monkeypatch`` restores the developer's
    values on teardown. Tests that need a specific cache dir still override this
    with ``monkeypatch.setenv``.
    """
    monkeypatch.setenv("PYNE_COMPILE_CACHE_DIR", str(_compile_cache_root))
    monkeypatch.setenv("PYNE_COMPILE_DISK_CACHE", "1")
    monkeypatch.setenv("PYNE_COMPILE_PREWARM", "1")


tests_dir = Path(__file__).parent
# Optional local-only example dir (not shipped). Prefer tests/fixtures for CI.
default_example_scripts_dir = tests_dir / "data" / "examples"


def pytest_addoption(parser: Parser):
    parser.addoption(
        "--example-scripts-dir",
        default=default_example_scripts_dir,
        type=Path,
        help="Optional directory of *.pine files for pinescript_filepath parametrization (not shipped).",
    )


def pytest_generate_tests(metafunc: Metafunc):
    if "pinescript_filepath" not in metafunc.fixturenames:
        return
    example_scripts_dir: Path = metafunc.config.getoption("--example-scripts-dir")
    pinescript_filepaths: list[Path] = []
    if example_scripts_dir.is_dir():
        pinescript_filepaths = sorted(example_scripts_dir.glob("*.pine"))
    if not pinescript_filepaths:
        # Avoid empty parametrize collection errors when no third-party corpus is present.
        metafunc.parametrize(
            "pinescript_filepath",
            [
                pytest.param(
                    None,
                    marks=pytest.mark.skip(
                        reason="no example *.pine scripts shipped (use --example-scripts-dir for local suites)"
                    ),
                )
            ],
            ids=["no-example-scripts"],
        )
        return
    metafunc.parametrize(
        argnames="pinescript_filepath",
        argvalues=pinescript_filepaths,
        ids=[path.name for path in pinescript_filepaths],
    )
