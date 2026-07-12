"""Pack dataclass + registry primitives. Kept free of submodule imports
to avoid circular deps when individual packs import `Pack`/`register_pack`."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..agent.tools import Tool, ToolRegistry


@dataclass
class Pack:
    name: str
    description: str
    roles: dict[str, str]
    tools: list[Tool] = field(default_factory=list)
    org_additions: list[tuple[str, str, str | None]] = field(default_factory=list)

    def install(self, roles_dir: Path, *, force: bool = False) -> list[str]:
        roles_dir.mkdir(parents=True, exist_ok=True)
        written: list[str] = []
        for role, text in self.roles.items():
            target = roles_dir / f"{role}.yaml"
            if target.exists() and not force:
                continue
            target.write_text(text, encoding="utf-8")
            written.append(role)
        return written

    def register(self, registry: ToolRegistry) -> None:
        for t in self.tools:
            registry.register(t)


_REGISTRY: dict[str, Callable[[], Pack]] = {}


def register_pack(name: str, factory: Callable[[], Pack]) -> None:
    _REGISTRY[name] = factory


def list_packs() -> list[str]:
    return sorted(_REGISTRY.keys())


def get_pack(name: str) -> Pack:
    if name not in _REGISTRY:
        raise KeyError(
            f"unknown pack: {name}. Available: {', '.join(sorted(_REGISTRY)) or '(none)'}"
        )
    return _REGISTRY[name]()


def register_all_pack_tools(registry: ToolRegistry) -> None:
    for factory in _REGISTRY.values():
        factory().register(registry)
