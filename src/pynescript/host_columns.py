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

"""Named per-bar host columns transported into compiled scripts.

A host supplies one float64 series per name. A compiled script that reads the
bare name gets ``<name>_arr[__bar_idx]`` from that series, or ``na`` when the
host omits it. The same names are exposed per bar in the interpret context so
both backends agree.

This module is deliberately dependency-free: the compiler and the runtime host
both import it, and it must never pull in Numba, Flask, or the evaluator.
"""

from __future__ import annotations


# First consumers: aggressor detection (Nov 2026) and bid/ask (Feb 2025).
# Add a name here and both the compiler signature and host packing pick it up.
HOST_COLUMN_NAMES: tuple[str, ...] = ("aggressor_side", "bid", "ask")


def host_column_array_name(name: str) -> str:
    """Return the generated array parameter name for a host column."""
    return f"{name}_arr"


def host_column_names_from_code(code: str) -> tuple[str, ...]:
    """Extract host-column names from a generated module's execute signature.

    The compiler inserts host-column params between ``time_arr`` and the
    realtime kwargs. This is the single source of truth used when rehydrating a
    :class:`~pynescript.compiler.engine.CompiledScript` from generated code (the
    visitor instance is not available on the disk-cache path).
    """
    import re

    match = re.search(r"def execute_script_compiled\(([^)]*)\)", code)
    if not match:
        return ()
    names: list[str] = []
    for part in match.group(1).split(","):
        pname = part.split("=", 1)[0].strip()
        if not pname.endswith("_arr"):
            continue
        bare = pname[: -len("_arr")]
        if bare in HOST_COLUMN_NAMES and bare not in names:
            names.append(bare)
    return tuple(sorted(names))
