"""Domain packs.

A `Pack` is a pluggable bundle of role yamls + tools. `ai-organism pack install
<name>` copies the role yamls into `config/roles/`. Pack tools are always
registered (gating happens via role yaml `tools:` globs, same as built-ins).

Each built-in pack module self-registers via `register_pack(...)` on import.
Importing this package therefore makes all built-in packs discoverable via
`list_packs()` / `get_pack(...)` / `register_all_pack_tools(...)`.
"""
from __future__ import annotations

from .core import (
    Pack,
    get_pack,
    list_packs,
    register_all_pack_tools,
    register_pack,
)

# Built-in packs self-register on import.
from . import software as _software  # noqa: E402,F401
from . import research as _research  # noqa: E402,F401
from . import ops as _ops            # noqa: E402,F401


__all__ = [
    "Pack",
    "get_pack",
    "list_packs",
    "register_all_pack_tools",
    "register_pack",
]
