"""Dashboard UX: agent names (not UUIDs), first-run guidance, truthful status."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import load_role_templates
from ai_organism.db import init_db
from ai_organism.llm.settings import save_llm_settings
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded_client(ws: Paths):
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    roles = load_role_templates(ws.roles_dir)
    name_to_id = seed_default_org(ws, OrgRegistry(ws.db_path), roles)
    return fastapi.TestClient(build_app(ws), raise_server_exceptions=True), name_to_id


def test_messages_show_agent_names_not_raw_uuid(workspace: Paths) -> None:
    client, name_to_id = _seeded_client(workspace)
    ada = name_to_id["Ada"]
    MessageBus(workspace.db_path).send(
        sender_id=None, recipient_id=ada, kind="directive",
        body="ship the demo", subject="Founder directive",
    )
    body = client.get("/messages").text
    # The recipient cell shows the name; the UUID never appears as cell *text*
    # (it survives only inside href/title/option-value attributes).
    assert "Ada" in body
    assert f">{ada}<" not in body  # not rendered as visible text anywhere


def test_approval_notices_do_not_count_as_open_escalations(workspace: Paths) -> None:
    """Approval requests are decided on /approvals (which has its own badge);
    counting their notification message as an 'open escalation' too showed
    dozens of phantom escalations that were already settled — and a chat
    reply there would not have approved anything."""
    from ai_organism.control import ControlState
    client, name_to_id = _seeded_client(workspace)
    ControlState(workspace.db_path).set("onboarding", "done")  # else "/" 303s to /welcome
    ada = name_to_id["Ada"]
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=ada, recipient_id=None, kind="escalation",
             subject="approval requested: repo.push",
             body="Agent requested approval for repo.push (approval #1).")
    # Only the approval notice exists → the overview counts 0 open
    # escalations and the escalations page does not list it.
    page = client.get("/").text
    assert '<a href="/escalations">0</a>' in page
    esc = client.get("/escalations").text
    assert "approval requested: repo.push" not in esc

    # A genuine question still counts and still renders.
    bus.send(sender_id=ada, recipient_id=None, kind="escalation",
             subject="Need budget", body="May I spend more?")
    esc = client.get("/escalations").text
    assert "Need budget" in esc


def test_audit_shows_actor_names(workspace: Paths) -> None:
    client, name_to_id = _seeded_client(workspace)
    # seed_default_org writes hire audit rows; actor names should resolve.
    text = client.get("/audit").text
    assert "Ada" in text or "Turing" in text


def test_settings_page_renders_model_tiers_section(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    body = client.get("/settings").text
    assert "Model Tiers" in body
    assert "/control/tiers" in body
    assert "tier-row-template" in body  # the JS row factory has its template


def test_control_tiers_saves_sorted_yaml_and_provider_key(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    resp = client.post("/control/tiers", data={
        # Deliberately unsorted; one untouched blank row that must be skipped.
        "tier_name": ["economy", "frontier", ""],
        "tier_provider": ["ollama", "anthropic", "openai"],
        "tier_model": ["llama3.2", "claude-opus-4-8", ""],
        "tier_max_rank": ["10", "2", "10"],
        "tier_cost": ["1", "12.5", "1"],
        "tier_key": ["", "sk-tier-secret", ""],
        "tier_base_url": ["http://127.0.0.1:11434/v1", "", ""],
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert "tiers_saved=1" in resp.headers["location"]

    from ai_organism.config import CompanyConfig
    cfg = CompanyConfig.load(workspace.company_yaml)
    assert [t.name for t in cfg.model_tiers] == ["frontier", "economy"]  # by max_rank
    assert cfg.model_tiers[0].provider == "anthropic"
    assert cfg.model_tiers[0].cost_multiplier == 12.5
    assert cfg.model_tiers[1].base_url == "http://127.0.0.1:11434/v1"

    from ai_organism.llm.settings import load_provider_key
    assert load_provider_key(workspace.db_path, "anthropic") == "sk-tier-secret"
    # And the tier resolution machinery accepts what the form wrote.
    from ai_organism.llm.tiers import tier_specs_from_config, tier_for
    specs = tier_specs_from_config(cfg)
    assert tier_for(specs, rank=1).name == "frontier"
    assert tier_for(specs, rank=7).name == "economy"


def test_control_tiers_rejects_bad_rows_without_writing(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    resp = client.post("/control/tiers", data={
        "tier_name": ["broken"],
        "tier_provider": ["not-a-provider"],
        "tier_model": ["x"],
        "tier_max_rank": ["3"],
        "tier_cost": ["1"],
        "tier_key": [""],
        "tier_base_url": [""],
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert "tiers_err=" in resp.headers["location"]
    from ai_organism.config import CompanyConfig
    assert CompanyConfig.load(workspace.company_yaml).model_tiers == []


def test_control_tiers_empty_submission_clears_tiers(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    client.post("/control/tiers", data={
        "tier_name": ["solo"], "tier_provider": ["mock"], "tier_model": ["m"],
        "tier_max_rank": ["10"], "tier_cost": ["1"], "tier_key": [""],
        "tier_base_url": [""],
    }, follow_redirects=False)
    from ai_organism.config import CompanyConfig
    assert len(CompanyConfig.load(workspace.company_yaml).model_tiers) == 1
    resp = client.post("/control/tiers", data={}, follow_redirects=False)
    assert resp.status_code == 303
    assert CompanyConfig.load(workspace.company_yaml).model_tiers == []


def test_settings_page_renders_company_and_habitat_sections(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    body = client.get("/settings").text
    assert "GitHub Habitat" in body and "/control/habitat" in body
    assert "/control/company" in body


def test_control_company_updates_identity(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    r = client.post("/control/company", data={
        "name": "Nightjar Robotics", "mission": "Build gentle machines.",
    }, follow_redirects=False)
    assert r.status_code == 303 and "company_saved=1" in r.headers["location"]
    from ai_organism.config import CompanyConfig
    cfg = CompanyConfig.load(workspace.company_yaml)
    assert cfg.name == "Nightjar Robotics"
    assert cfg.mission == "Build gentle machines."


def test_control_habitat_saves_settings_and_token(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    r = client.post("/control/habitat", data={
        "enabled": "1",
        "remote": "https://github.com/acme/widget.git",
        "github_repo": "acme/widget",
        "token": "ghp_test_secret",
        "default_branch": "main",
        "branch_prefix": "aiorg/",
        "allow_push": "1",
        "allow_merge": "1",
        "max_fix_attempts": "3",
    }, follow_redirects=False)
    assert r.status_code == 303 and "habitat_saved=1" in r.headers["location"]

    from ai_organism.config import CompanyConfig
    hab = CompanyConfig.load(workspace.company_yaml).habitat
    assert hab.enabled is True
    assert hab.remote == "https://github.com/acme/widget.git"
    assert hab.github_repo == "acme/widget"
    assert hab.allow_merge is True
    assert hab.max_fix_attempts == 3
    # The token lives in the company DB, never in the yaml.
    assert "ghp_test_secret" not in workspace.company_yaml.read_text(encoding="utf-8")
    from ai_organism.agent.repo_tools import GITHUB_TOKEN_PROVIDER
    from ai_organism.llm.settings import load_provider_key
    assert load_provider_key(workspace.db_path, GITHUB_TOKEN_PROVIDER) == "ghp_test_secret"
    # And the runtime-facing config dict picks it up.
    from ai_organism.agent.repo_tools import _token, habitat_config_dict
    cfg = CompanyConfig.load(workspace.company_yaml)
    assert _token(habitat_config_dict(cfg, workspace.db_path)) == "ghp_test_secret"


def test_control_habitat_rejects_bad_input(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    r = client.post("/control/habitat", data={
        "enabled": "1", "remote": "", "github_repo": "",
    }, follow_redirects=False)
    assert "habitat_err=" in r.headers["location"]
    r = client.post("/control/habitat", data={
        "enabled": "1", "remote": "https://github.com/a/b.git",
        "github_repo": "not a repo",
    }, follow_redirects=False)
    assert "habitat_err=" in r.headers["location"]
    from ai_organism.config import CompanyConfig
    assert CompanyConfig.load(workspace.company_yaml).habitat.enabled is False


def test_control_habitat_test_endpoint_offline_paths(workspace: Paths, tmp_path) -> None:
    """The two no-network verdicts: not configured, and git-only mode."""
    client, _ = _seeded_client(workspace)
    r = client.post("/control/habitat/test")
    assert "Save the habitat" in r.text

    client.post("/control/habitat", data={
        "enabled": "1", "remote": str(tmp_path / "local-repo"),
        "github_repo": "",
    }, follow_redirects=False)
    r = client.post("/control/habitat/test")
    assert "git-only mode" in r.text


def test_overview_warns_when_provider_needs_key(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    save_llm_settings(workspace.db_path, provider="openai")  # requires a key, none set
    home = client.get("/").text
    assert "Connect an AI provider to begin" in home
    assert "Open the setup guide" in home


def test_overview_prompts_launch_when_ready_but_idle(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    # A configured provider that needs no key, and no turns have run yet.
    save_llm_settings(workspace.db_path, provider="mock")
    home = client.get("/").text
    assert "You're ready to launch" in home


def test_topbar_status_is_idle_when_no_worker(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    assert ">Idle<" in client.get("/").text


# -------------------- starter directives + auto-wake --------------------

def test_chat_shows_starter_chips_only_before_first_message(
        workspace: Paths, monkeypatch) -> None:
    client, name_to_id = _seeded_client(workspace)
    page = client.get("/chat").text
    assert "First moves" in page and "starter-chip" in page
    assert "Launch plan" in page

    import subprocess

    class _FakeProc:
        pid = 4243
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _FakeProc())

    client.post("/control/chat", data={"body": "hello team", "to": ""})
    page = client.get("/chat").text
    assert "First moves" not in page  # conversation started, chips retire


def test_sending_chat_wakes_the_worker(workspace: Paths, monkeypatch) -> None:
    client, _ = _seeded_client(workspace)
    from ai_organism.control import ControlState

    spawned = {}

    class _FakeProc:
        pid = 7777

    import subprocess

    def _fake_popen(args, **k):
        spawned["args"] = args
        return _FakeProc()
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    ctrl = ControlState(workspace.db_path)
    assert not ctrl.get("worker_pid")
    r = client.post("/control/chat", data={"body": "wake up", "to": ""},
                    follow_redirects=False)
    assert r.status_code == 303
    assert ctrl.get("worker_pid") == "7777"
    assert "--wait-for-work" in spawned["args"]


def test_sending_directive_wakes_the_worker(workspace: Paths, monkeypatch) -> None:
    client, _ = _seeded_client(workspace)
    from ai_organism.control import ControlState

    class _FakeProc:
        pid = 8888

    import subprocess
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _FakeProc())

    client.post("/control/directive", data={"body": "ship it", "to": ""})
    assert ControlState(workspace.db_path).get("worker_pid") == "8888"


# ---------------------------------------------------------------------------
# Settings completeness: no feature should require editing company.yaml.
# ---------------------------------------------------------------------------


def test_refresh_models_without_key_answers_need_key_not_401(
    workspace: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No key anywhere → a friendly need_key answer with curated suggestions,
    and no network round-trip that would surface a raw 401."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    client, _ = _seeded_client(workspace)
    data = client.post("/control/llm/models", data={"provider": "anthropic"}).json()
    assert data["ok"] is False
    assert data["need_key"] is True
    assert data["models"]  # suggested models still populate the datalist
    assert "401" not in (data.get("error") or "")
    assert "HTTPStatusError" not in (data.get("error") or "")


def test_refresh_models_maps_provider_401_to_human_sentence(
    workspace: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    import ai_organism.llm.models as llm_models

    async def _reject(resolved):
        req = httpx.Request("GET", "https://api.anthropic.com/v1/models")
        raise httpx.HTTPStatusError(
            "boom", request=req, response=httpx.Response(401, request=req))

    monkeypatch.setattr(llm_models, "list_models", _reject)
    client, _ = _seeded_client(workspace)
    data = client.post("/control/llm/models", data={
        "provider": "anthropic", "api_key": "sk-bogus"}).json()
    assert data["ok"] is False
    assert "rejected the key" in data["error"]
    assert "HTTPStatusError" not in data["error"]
    assert data["models"]  # fallback suggestions still offered


def test_budgets_panel_saves_and_clears(workspace: Paths) -> None:
    from ai_organism.config import CompanyConfig

    client, _ = _seeded_client(workspace)
    resp = client.post("/control/budgets", data={
        "tokens_per_day": "50000", "price_per_1k": "0.012",
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert "budgets_saved=1" in resp.headers["location"]
    cfg = CompanyConfig.load(workspace.company_yaml)
    assert cfg.tokens_per_day_global == 50000
    assert cfg.price_per_1k_tokens == pytest.approx(0.012)
    # The form round-trips the saved values.
    body = client.get("/settings").text
    assert 'value="50000"' in body

    # Nonsense is refused with a message, not a 500.
    resp = client.post("/control/budgets", data={
        "tokens_per_day": "lots", "price_per_1k": "0"}, follow_redirects=False)
    assert "budgets_err" in resp.headers["location"]
    resp = client.post("/control/budgets", data={
        "tokens_per_day": "-5", "price_per_1k": "0"}, follow_redirects=False)
    assert "budgets_err" in resp.headers["location"]

    # Zeros mean "off" and remove the keys entirely.
    client.post("/control/budgets", data={
        "tokens_per_day": "0", "price_per_1k": ""}, follow_redirects=False)
    cfg = CompanyConfig.load(workspace.company_yaml)
    assert cfg.tokens_per_day_global == 0
    assert cfg.price_per_1k_tokens == 0.0


def test_publish_targets_editor_saves_renders_and_clears(workspace: Paths) -> None:
    from ai_organism.config import CompanyConfig

    client, _ = _seeded_client(workspace)
    resp = client.post("/control/publish", data={
        "pub_name": ["docs", "team-slack", ""],
        "pub_kind": ["folder", "webhook", "folder"],
        "pub_dest": ["C:/sites/docs", "https://hooks.slack.com/services/T00/B00/x", ""],
        "pub_trusted": ["0", "1", "0"],
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert "publish_saved=1" in resp.headers["location"]
    cfg = CompanyConfig.load(workspace.company_yaml)
    by_name = {t.name: t for t in cfg.publish_targets}
    assert by_name["docs"].kind == "folder"
    assert by_name["docs"].path == "C:/sites/docs"
    assert by_name["team-slack"].url.startswith("https://hooks.slack.com/")
    assert by_name["team-slack"].trusted is True
    # The habitat page shows them.
    body = client.get("/habitat").text
    assert "team-slack" in body and "docs" in body

    # Insecure webhook URLs are refused.
    resp = client.post("/control/publish", data={
        "pub_name": ["bad"], "pub_kind": ["webhook"],
        "pub_dest": ["http://plain.example.com/hook"], "pub_trusted": ["1"],
    }, follow_redirects=False)
    assert "publish_err" in resp.headers["location"]

    # An empty submission clears the list.
    client.post("/control/publish", data={}, follow_redirects=False)
    cfg = CompanyConfig.load(workspace.company_yaml)
    assert cfg.publish_targets == []


def test_publish_save_preserves_advanced_yaml_keys(workspace: Paths) -> None:
    """token_env/max_inline_bytes aren't editable in the UI (a shared host
    must not let visitors name server env vars) but must survive a UI save."""
    import yaml

    from ai_organism.config import CompanyConfig

    data = yaml.safe_load(workspace.company_yaml.read_text(encoding="utf-8")) or {}
    data["publish_targets"] = [{
        "name": "api", "kind": "webhook", "url": "https://api.example.com/hook",
        "trusted": True, "token_env": "MY_HOOK_TOKEN", "max_inline_bytes": 5000,
    }]
    workspace.company_yaml.write_text(
        yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    client, _ = _seeded_client(workspace)
    client.post("/control/publish", data={
        "pub_name": ["api"], "pub_kind": ["webhook"],
        "pub_dest": ["https://api.example.com/hook"], "pub_trusted": ["1"],
    }, follow_redirects=False)
    t = CompanyConfig.load(workspace.company_yaml).publish_targets[0]
    assert t.token_env == "MY_HOOK_TOKEN"
    assert t.max_inline_bytes == 5000


def test_no_page_tells_the_founder_to_edit_company_yaml(workspace: Paths) -> None:
    """Everything is configurable from the dashboard; pages deep-link to
    Settings sections instead of pointing at config files."""
    client, _ = _seeded_client(workspace)
    for path in ("/economy", "/ecosystem", "/habitat", "/settings"):
        assert "company.yaml" not in client.get(path).text, path
    # The observe pages point at the Settings anchors instead.
    assert "/settings#budgets" in client.get("/economy").text
    assert "/settings#budgets" in client.get("/ecosystem").text
    assert "/settings#habitat" in client.get("/habitat").text


def test_settings_has_jump_bar_and_new_panels(workspace: Paths) -> None:
    client, _ = _seeded_client(workspace)
    body = client.get("/settings").text
    assert 'class="settings-nav' in body
    for anchor in ("#company", "#provider", "#habitat", "#tiers", "#budgets", "#publish"):
        assert f'href="{anchor}"' in body
    assert "/control/budgets" in body
    assert "/control/publish" in body
    assert "pub-row-template" in body
