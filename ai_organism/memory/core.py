"""Core memory: a small, self-curated markdown file that ALWAYS goes into the prompt.

Hard cap on size. When the cap is exceeded the agent must compact (a separate tool
call). Compaction itself is a measurable skill.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

DEFAULT_SOFT_CAP = 4_000
DEFAULT_HARD_CAP = 8_000


@dataclass
class CoreMemory:
    path: Path
    soft_cap: int = DEFAULT_SOFT_CAP
    hard_cap: int = DEFAULT_HARD_CAP

    def read(self) -> str:
        if not self.path.exists():
            return ""
        return self.path.read_text(encoding="utf-8")

    def write(self, content: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(content[: self.hard_cap], encoding="utf-8")

    def append(self, line: str) -> tuple[bool, str]:
        line = line.rstrip() + "\n"
        existing = self.read()
        new = existing + line
        if len(new) > self.hard_cap:
            return False, (
                f"core memory full ({len(existing)} chars; hard cap {self.hard_cap}). "
                "Call memory.core_compact first."
            )
        self.write(new)
        warn = ""
        if len(new) > self.soft_cap:
            warn = f" (warning: {len(new)}/{self.hard_cap}, consider compacting)"
        return True, f"appended{warn}"

    def size(self) -> int:
        return len(self.read())
