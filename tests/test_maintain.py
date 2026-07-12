"""`ai-organism maintain` — the one-command autonomous maintainer session:
ingest habitat issues → work the scheduler → summarize → brief the Founder."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.cli import app as cli_app
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    monkeypatch.delenv("AI_ORGANISM_ROOT", raising=False)
    monkeypatch.setenv("AI_ORGANISM_BACKEND", "mock")
    monkeypatch.chdir(tmp_path)
    return p


def _seed(p: Paths) -> dict[str, str]:
    roles = load_role_templates(p.roles_dir)
    reg = OrgRegistry(p.db_path)
    return seed_default_org(p, reg, roles)


def _enable_habitat(p: Paths) -> None:
    # git-only habitat (no github_repo): `maintain` skips issue ingest but the
    # session itself runs against existing work.
    remote = json.dumps(str(p.root / "remote.git"))
    p.company_yaml.write_text(
        p.company_yaml.read_text(encoding="utf-8").rstrip()
        + f"\nhabitat:\n  enabled: true\n  remote: {remote}\n",
        encoding="utf-8",
    )


def test_maintain_requires_habitat(workspace: Paths) -> None:
    _seed(workspace)
    result = CliRunner().invoke(cli_app, ["maintain", "--turns", "1"])
    assert result.exit_code == 1
    assert "no habitat configured" in result.output


def test_maintain_works_summarizes_and_briefs(workspace: Paths) -> None:
    ids = _seed(workspace)
    _enable_habitat(workspace)
    # Give the org something to do — idle agents are not scheduled.
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=ids["Ada"], kind="directive",
             subject="Founder directive", body="Ship the maintenance batch.")

    result = CliRunner().invoke(cli_app, ["maintain", "--turns", "2"])
    assert result.exit_code == 0, result.output
    assert "git-only habitat" in result.output   # issue ingest skipped, not fatal
    assert "session summary" in result.output
    with connect(workspace.db_path) as c:
        briefings = c.execute("SELECT COUNT(*) AS n FROM briefings").fetchone()["n"]
        turns = c.execute("SELECT COUNT(*) AS n FROM turns").fetchone()["n"]
    assert turns >= 1        # the scheduler actually worked
    assert briefings >= 1    # ...and the Founder got briefed at the end


def test_maintain_no_brief_flag(workspace: Paths) -> None:
    _seed(workspace)
    _enable_habitat(workspace)
    result = CliRunner().invoke(
        cli_app, ["maintain", "--turns", "1", "--issues", "0", "--no-brief"])
    assert result.exit_code == 0, result.output
    with connect(workspace.db_path) as c:
        briefings = c.execute("SELECT COUNT(*) AS n FROM briefings").fetchone()["n"]
    assert briefings == 0
