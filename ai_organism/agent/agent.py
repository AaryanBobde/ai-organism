"""The Agent object — bundles record + memory + role template."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..config import RoleTemplate
from ..memory import CoreMemory, EpisodicMemory
from ..org import AgentRecord
from ..storage.paths import Paths


@dataclass
class Agent:
    record: AgentRecord
    role: RoleTemplate
    core_memory: CoreMemory
    episodic: EpisodicMemory
    workspace: Path

    @classmethod
    def hydrate(
        cls,
        paths: Paths,
        record: AgentRecord,
        role: RoleTemplate,
        *,
        core_caps: tuple[int, int] | None = None,
        seed_core_memory: str | None = None,
    ) -> "Agent":
        """Load (or create) the per-agent on-disk state.

        `core_caps` overrides the soft/hard caps for the markdown core memory
        (see CompanyConfig.memory). `seed_core_memory` is used only when the
        agent's `core_memory.md` does not yet exist — primarily for memory
        carryover from a fired predecessor.
        """
        adir = paths.agent_dir(record.id)
        adir.mkdir(parents=True, exist_ok=True)
        if core_caps is not None:
            core = CoreMemory(adir / "core_memory.md",
                              soft_cap=int(core_caps[0]), hard_cap=int(core_caps[1]))
        else:
            core = CoreMemory(adir / "core_memory.md")
        if not core.path.exists():
            header = (
                f"# {record.name} — {record.role} (rank {record.rank})\n"
                f"Hired: {record.hire_date}\n"
                f"Manager: {record.manager_id or 'Founder'}\n\n"
            )
            if seed_core_memory:
                # Reserve room for header within the hard cap.
                budget = max(0, core.hard_cap - len(header) - 64)
                inherited = seed_core_memory.strip()[:budget]
                body = (
                    "## Inherited from predecessor (compacted)\n"
                    f"{inherited}\n\n"
                    "## My current goals\n(carry these forward or replace)\n"
                )
            else:
                body = (
                    "## What I know\n(empty — to be filled by me)\n\n"
                    "## My current goals\n(none yet)\n"
                )
            core.write(header + body)
        episodic = EpisodicMemory(adir / "episodic.sqlite")
        return cls(record=record, role=role, core_memory=core, episodic=episodic, workspace=adir)
