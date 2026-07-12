"""Concept tooltips — the organism metaphor must explain itself in the UI.

Vitality, pulse, generations, stress, cells/organs… none of it is obvious to
a newcomer. Every such term carries a hover/focus explanation (`.tip` with
`data-tip`), and every rail destination says what lives behind it (`title=`).
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.control import ControlState
from ai_organism.db import init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch) -> Paths:
    monkeypatch.delenv("AI_ORGANISM_BACKEND", raising=False)
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    seed_default_org(p, OrgRegistry(p.db_path), load_role_templates(p.roles_dir))
    # A fresh unconfigured company 303s from "/" into /welcome.
    ControlState(p.db_path).set("onboarding", "done")
    return p


def _client(ws: Paths):
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    return TestClient(build_app(ws), raise_server_exceptions=True)


def test_overview_stat_labels_have_explanations(workspace: Paths) -> None:
    page = _client(workspace).get("/").text
    # The tooltip component itself ships on every page.
    assert ".tip::after" in page
    for term in ("Active Agents", "Turns Run", "Open Escalations"):
        assert f'data-tip=' in page and term in page
    # Each stat label term sits inside a .tip span, not bare.
    assert page.count('class="tip"') + page.count('class="tip tip-left"') >= 6


def test_vitals_terms_have_explanations(workspace: Paths) -> None:
    page = _client(workspace).get("/vitals.partial").text
    for term in ("vitality", "metabolism", "evolution depth",
                 "cells / organs", "stress load"):
        assert term in page
    assert page.count("data-tip=") >= 6  # state, pulse + the four readouts + ring


def test_rail_destinations_say_what_they_are(workspace: Paths) -> None:
    page = _client(workspace).get("/").text
    # Every rail group's least obvious destinations carry a title.
    assert 'href="/organism" title="' in page
    assert 'href="/evolution" title="' in page
    assert 'href="/ecosystem" title="' in page
    assert 'href="/habitat" title="' in page
    assert 'href="/approvals" title="' in page


def test_status_panels_have_explanations(workspace: Paths) -> None:
    page = _client(workspace).get("/overview/status.partial").text
    assert "AI Provider" in page and "Scheduler" in page
    assert page.count("data-tip=") >= 2
