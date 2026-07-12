"""Filesystem layout. One source of truth for where things live."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def company_yaml(self) -> Path:
        return self.config_dir / "company.yaml"

    @property
    def roles_dir(self) -> Path:
        return self.config_dir / "roles"

    @property
    def prompts_dir(self) -> Path:
        return self.config_dir / "prompts"

    @property
    def data_dir(self) -> Path:
        return self.root / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ai_organism.sqlite"

    @property
    def agents_dir(self) -> Path:
        return self.data_dir / "agents"

    @property
    def deliverables_dir(self) -> Path:
        """Frozen copies of task artifacts, immutable after task closure.

        Workspace files keep changing as agents work; deliverables are the
        snapshot taken at `task.close`, served by the dashboard's
        Deliverables view. Layout: deliverables/<task_id>/<relative name>.
        """
        return self.data_dir / "deliverables"

    def agent_dir(self, agent_id: str) -> Path:
        return self.agents_dir / agent_id

    def workspace_dir(self, agent_id: str) -> Path:
        """Per-agent sandbox for `shell.exec`/`fs.*` tools.

        Resolved via `Path.resolve()` so symlink escapes don't fool the
        containment check in `ai_organism.agent.sandbox.resolve_in_workspace`.
        """
        ws = self.agent_dir(agent_id) / "workspace"
        ws.mkdir(parents=True, exist_ok=True)
        return ws.resolve()

    def ensure(self) -> None:
        for p in [self.config_dir, self.roles_dir, self.prompts_dir, self.data_dir, self.agents_dir]:
            p.mkdir(parents=True, exist_ok=True)
