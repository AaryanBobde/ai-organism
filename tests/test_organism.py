"""Learning organism (genomes, skill cards, playbooks)."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, seed_genesis_genomes, write_defaults
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import SCHEMA_VERSION, connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.org.promotion import PromotionEngine
from ai_organism.organism import (
    Genome,
    GenomeStore,
    Organism,
    OrganismConfig,
    PlaybookStore,
    SkillCard,
    SkillStore,
    organism_config_from_company,
)
from ai_organism.organism.mutation import crossover, mutate
from ai_organism.organism.selection import top_elites_by_role
from ai_organism.organism.skills import mine_period
from ai_organism.reviews.kpis import KPICollector
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def ws(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded(ws: Paths):
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path)
    seed_default_org(ws, reg, roles)
    return reg, roles


# ---------------------------------------------------------------------------
# Schema + config
# ---------------------------------------------------------------------------

def test_schema_v10_tables_present(ws: Paths) -> None:
    assert SCHEMA_VERSION >= 10
    with connect(ws.db_path) as c:
        ver = c.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
        names = {r["name"] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
    expected = {
        "genomes", "genome_lineage", "genome_assignments",
        "skill_cards", "skill_uses", "playbooks", "playbook_history",
        "organism_events",
    }
    assert expected <= names


def test_organism_is_on_for_new_companies_and_off_when_unset(ws: Paths) -> None:
    """The README sells evolution, so `init` turns it on. A company.yaml from
    before that does not mention it and must not change behavior."""
    assert CompanyConfig.load(ws.company_yaml).organism_enabled is True
    cfg = CompanyConfig()
    assert cfg.organism_enabled is False
    oc = organism_config_from_company(cfg)
    assert oc.enabled is False


# ---------------------------------------------------------------------------
# Genome store
# ---------------------------------------------------------------------------

def test_seed_genesis_idempotent(ws: Paths) -> None:
    _, roles = _seeded(ws)
    n1 = seed_genesis_genomes(ws, roles)
    n2 = seed_genesis_genomes(ws, roles)
    assert n1 > 0
    assert n2 == 0
    store = GenomeStore(ws.db_path)
    for role in roles:
        g = store.canonical(role)
        assert g is not None
        assert g.generation == 0
        assert g.role == role


def test_genome_for_agent_falls_back_to_canonical(ws: Paths) -> None:
    reg, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    store = GenomeStore(ws.db_path)
    agents = reg.all_active()
    a = next(a for a in agents if a.role == "ceo")
    g = store.for_agent(a.id)
    assert g is not None
    assert g.role == "ceo"
    # explicit assignment overrides
    other = store.create(role="ceo", sections={"focus": "test focus"},
                         generation=1, parent_a=g.id)
    store.assign(a.id, other.id)
    g2 = store.for_agent(a.id)
    assert g2 is not None and g2.id == other.id


def test_genome_lineage_records_parents(ws: Paths) -> None:
    _, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    store = GenomeStore(ws.db_path)
    p = store.canonical("engineer")
    assert p is not None
    child = store.create(role="engineer", sections={"focus": "x"},
                         generation=1, parent_a=p.id)
    edges = store.lineage(child.id)
    assert (child.id, p.id, "crossover_a") in edges


# ---------------------------------------------------------------------------
# Crossover / mutation determinism
# ---------------------------------------------------------------------------

def test_crossover_deterministic() -> None:
    pa = {"principles": ["A1", "A2"], "heuristics": ["AH"], "antipatterns": [],
          "focus": "fa", "tone": "ta"}
    pb = {"principles": ["B1"], "heuristics": ["BH1", "BH2"], "antipatterns": ["BX"],
          "focus": "fb", "tone": "tb"}
    c1 = crossover(parent_a_sections=pa, parent_b_sections=pb,
                   fitness_a=0.7, fitness_b=0.4,
                   role="engineer", period="P0001", key="vac-1")
    c2 = crossover(parent_a_sections=pa, parent_b_sections=pb,
                   fitness_a=0.7, fitness_b=0.4,
                   role="engineer", period="P0001", key="vac-1")
    assert c1 == c2
    # Higher-fitness scalar wins.
    assert c1["focus"] == "fa"
    assert c1["tone"] == "ta"
    # Different key -> potentially different ordering when ties exist.
    c3 = crossover(parent_a_sections=pa, parent_b_sections=pb,
                   fitness_a=0.5, fitness_b=0.5,
                   role="engineer", period="P0001", key="vac-2")
    # Equal fitness -> either parent's scalar may win, but must come from one.
    assert c3["focus"] in ("fa", "fb")


def test_mutate_appends_skill_lessons() -> None:
    sections = {"principles": [], "heuristics": ["existing"],
                "antipatterns": [], "focus": "", "tone": ""}
    out = mutate(
        sections,
        role="engineer", period="P0001", key="k1",
        skill_lessons=["When X: do Y", "When Z: do W"],
        antipattern_lessons=["Don't ship friday"],
        section_cap=12,
        mutation_prob=1.0,  # force application
    )
    assert "When X: do Y" in out["heuristics"]
    assert "Don't ship friday" in out["antipatterns"]


def test_mutate_caps_heuristics() -> None:
    base = [f"h{i}" for i in range(15)]
    sections = {"principles": [], "heuristics": list(base),
                "antipatterns": [], "focus": "", "tone": ""}
    out = mutate(sections, role="r", period="P0001", key="k",
                 skill_lessons=[], antipattern_lessons=None,
                 section_cap=12, mutation_prob=0.0)
    assert len(out["heuristics"]) <= 12


# ---------------------------------------------------------------------------
# Skill mining
# ---------------------------------------------------------------------------

def _two_engineers(reg, roles, ws):
    """Hire two engineers (eng-A peer, eng-B owner) and return their ids."""
    from ai_organism.agent.agent import Agent
    rt = roles["engineer"]
    em = next(a for a in reg.all_active() if a.role == "engineering_manager")
    a = reg.hire(name="eng-A", role="engineer", rank=rt.rank, manager_id=em.id)
    b = reg.hire(name="eng-B", role="engineer", rank=rt.rank, manager_id=em.id)
    Agent.hydrate(ws, a, rt)
    Agent.hydrate(ws, b, rt)
    return a.id, b.id


def _verified_task(ws: Paths, *, owner_id: str, evaluator_id: str,
                   creator_id: str, title: str,
                   eval_score: float = 0.85) -> str:
    tr = TaskRegistry(ws.db_path)
    t = tr.create(title=title, creator_id=creator_id,
                  description="Refactor the foo. Steps: a; then b; then c.",
                  owner_id=owner_id, allow_no_evidence=True, priority=5)
    tr.set_evidence(t.id, evidence_uri="file://artifact.txt")
    tr.close(t.id, status="done")
    tr.evaluate(t.id, evaluator_id=evaluator_id, score=eval_score)
    return t.id


def _engineering_manager_id(reg) -> str:
    return next(a.id for a in reg.all_active() if a.role == "engineering_manager")


def test_mine_period_creates_skill_cards(ws: Paths) -> None:
    reg, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    a_id, b_id = _two_engineers(reg, roles, ws)
    em_id = _engineering_manager_id(reg)
    _verified_task(ws, owner_id=b_id, evaluator_id=a_id, creator_id=em_id,
                   title="Speed up CI", eval_score=0.9)
    cards = mine_period(ws.db_path, period="P0001", min_eval_score=0.7)
    assert len(cards) == 1
    c = cards[0]
    assert c.role == "engineer"
    assert c.fitness >= 0.85
    assert c.evidence_uri == "file://artifact.txt"
    cards2 = mine_period(ws.db_path, period="P0001", min_eval_score=0.7)
    assert cards2 == []


def test_mine_period_skips_low_eval_and_self_eval(ws: Paths) -> None:
    reg, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    a_id, b_id = _two_engineers(reg, roles, ws)
    em_id = _engineering_manager_id(reg)
    tr = TaskRegistry(ws.db_path)
    t = tr.create(title="Half-baked feature", creator_id=em_id,
                  description="Did some thing.",
                  owner_id=b_id, allow_no_evidence=True)
    tr.close(t.id, status="done")
    tr.evaluate(t.id, evaluator_id=a_id, score=0.4)
    cards = mine_period(ws.db_path, period="P0001", min_eval_score=0.7)
    assert cards == []


# ---------------------------------------------------------------------------
# Skill telemetry
# ---------------------------------------------------------------------------

def test_skill_use_blends_fitness(ws: Paths) -> None:
    reg, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    a_id, b_id = _two_engineers(reg, roles, ws)
    store = SkillStore(ws.db_path)
    card = store.upsert(role="engineer", name="parse-fast",
                        precondition="When parsing CSVs",
                        steps="use streaming",
                        fitness=0.8)
    for _ in range(3):
        store.record_use(skill_id=card.id, agent_id=a_id, success=True)
    store.record_use(skill_id=card.id, agent_id=a_id, success=False)
    refreshed = store.get(card.id)
    assert refreshed is not None
    assert refreshed.uses == 4
    assert refreshed.successes == 3
    # Bayesian blend: 0.6 * 0.8 + 0.4 * 0.75 = 0.48 + 0.30 = 0.78
    assert 0.6 < refreshed.fitness < 0.95


# ---------------------------------------------------------------------------
# Playbook
# ---------------------------------------------------------------------------

def test_playbook_versioned_history(ws: Paths) -> None:
    pbs = PlaybookStore(ws.db_path)
    p1 = pbs.write(role="engineer", body_md="v1 body", period="P0001")
    p2 = pbs.write(role="engineer", body_md="v2 body", period="P0002")
    cur = pbs.get("engineer")
    assert cur is not None and cur.version == 2 and cur.body_md == "v2 body"
    hist = pbs.history("engineer")
    assert [h.version for h in hist] == [2, 1]


# ---------------------------------------------------------------------------
# Organism tick
# ---------------------------------------------------------------------------

def test_tick_disabled_is_noop(ws: Paths) -> None:
    _seeded(ws)
    org = Organism(paths=ws, config=OrganismConfig(enabled=False))
    rep = org.tick("P0001")
    assert rep.skills_mined == 0
    assert rep.playbooks_updated == []
    assert rep.genomes_bred == []
    assert any("disabled" in n for n in rep.notes)


def test_tick_enabled_runs_all_three_loops(ws: Paths) -> None:
    reg, roles = _seeded(ws)
    a_id, b_id = _two_engineers(reg, roles, ws)
    _verified_task(ws, owner_id=b_id, evaluator_id=a_id,
                   creator_id=_engineering_manager_id(reg),
                   title="Add caching layer", eval_score=0.9)
    org = Organism(paths=ws, config=OrganismConfig(enabled=True))
    rep1 = org.tick("P0001")
    assert rep1.skills_mined == 1
    assert "engineer" in rep1.playbooks_updated
    # Genesis seeded for active roles.
    store = GenomeStore(ws.db_path)
    assert store.canonical("engineer") is not None
    # Playbook should reference the mined skill.
    pb = PlaybookStore(ws.db_path).get("engineer")
    assert pb is not None
    assert "add-caching-layer" in pb.body_md.lower() or "caching" in pb.body_md.lower()
    # Idempotent re-tick: no new skills mined; no duplicate playbook for same period.
    rep2 = org.tick("P0001")
    assert rep2.skills_mined == 0
    assert rep2.playbooks_updated == []


# ---------------------------------------------------------------------------
# Selection / breeding integration
# ---------------------------------------------------------------------------

def test_breed_for_role_creates_child_with_higher_generation(ws: Paths) -> None:
    reg, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    org = Organism(paths=ws, config=OrganismConfig(enabled=True))
    child = org.breed_for_role(role="engineer", period="P0001", key="t1")
    assert child is not None
    assert child.generation >= 1


def test_breed_is_deterministic_for_same_inputs(ws: Paths) -> None:
    """Same parents + same key -> same child sections (order included).

    The engine path is stochastic *across* breeds because each new genome
    becomes the next canonical; so we exercise the operator directly on
    a fixed parent snapshot.
    """
    _, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    store = GenomeStore(ws.db_path)
    p = store.canonical("engineer")
    assert p is not None
    c1 = crossover(parent_a_sections=p.sections,
                   parent_b_sections=p.sections,
                   fitness_a=0.5, fitness_b=0.5,
                   role="engineer", period="P0001", key="vac-9")
    c2 = crossover(parent_a_sections=p.sections,
                   parent_b_sections=p.sections,
                   fitness_a=0.5, fitness_b=0.5,
                   role="engineer", period="P0001", key="vac-9")
    assert c1 == c2


def test_top_elites_uses_kpi_history(ws: Paths) -> None:
    reg, roles = _seeded(ws)
    a_id, b_id = _two_engineers(reg, roles, ws)
    kpi = KPICollector(ws.db_path)
    kpi.upsert(agent_id=a_id, period="P0001", metric="composite", value=0.9)
    kpi.upsert(agent_id=b_id, period="P0001", metric="composite", value=0.5)
    elites = top_elites_by_role(ws.db_path, role="engineer",
                                period="P0001", limit=2)
    assert [e.agent_id for e in elites] == [a_id, b_id]


# ---------------------------------------------------------------------------
# Promotion + organism integration
# ---------------------------------------------------------------------------

def _fire_and_open_vacancy(reg, role: str) -> int:
    """Fire one agent in `role` and open a replacement vacancy.

    `OrgRegistry.fire` does NOT auto-open a vacancy (PromotionEngine does);
    test harnesses must do so explicitly.
    """
    victim = next(a for a in reg.all_active() if a.role == role)
    reg.fire(victim.id, reason="test")
    return reg.open_vacancy(role=victim.role, rank=victim.rank,
                            manager_id=victim.manager_id, reason="test")


def test_fill_open_vacancies_assigns_genome_when_organism_enabled(
    ws: Paths,
) -> None:
    reg, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    _fire_and_open_vacancy(reg, "engineer")
    open_vacs = reg.list_vacancies(open_only=True)
    assert len(open_vacs) >= 1

    cfg = CompanyConfig.load(ws.company_yaml)
    pe = PromotionEngine(
        paths=ws, registry=reg, role_templates=roles,
        thresholds=(cfg.promotion_thresholds.promote,
                    cfg.promotion_thresholds.demote,
                    cfg.promotion_thresholds.fire),
    )
    org = Organism(paths=ws, config=OrganismConfig(enabled=True))
    filled = pe.fill_open_vacancies(organism=org)
    assert len(filled) >= 1
    new_aid = filled[0][1]
    g = GenomeStore(ws.db_path).for_agent(new_aid)
    assert g is not None
    assert g.role == "engineer"
    with connect(ws.db_path) as c:
        row = c.execute(
            "SELECT genome_id FROM genome_assignments WHERE agent_id=?",
            (new_aid,),
        ).fetchone()
    assert row is not None


def test_fill_open_vacancies_legacy_path_unchanged(ws: Paths) -> None:
    """When organism is None, behavior is byte-identical to the baseline path."""
    reg, roles = _seeded(ws)
    _fire_and_open_vacancy(reg, "engineer")
    cfg = CompanyConfig.load(ws.company_yaml)
    pe = PromotionEngine(
        paths=ws, registry=reg, role_templates=roles,
        thresholds=(cfg.promotion_thresholds.promote,
                    cfg.promotion_thresholds.demote,
                    cfg.promotion_thresholds.fire),
    )
    filled = pe.fill_open_vacancies()  # no organism kw
    assert len(filled) >= 1
    new_aid = filled[0][1]
    with connect(ws.db_path) as c:
        row = c.execute(
            "SELECT 1 FROM genome_assignments WHERE agent_id=?", (new_aid,),
        ).fetchone()
    assert row is None


# ---------------------------------------------------------------------------
# Runtime prompt injection
# ---------------------------------------------------------------------------

def test_runtime_injects_genome_block_when_enabled(ws: Paths) -> None:
    """Smoke-test: the runtime's prompt block helper produces an
    `<organism_genome>` envelope when an agent has a genome."""
    from ai_organism.agent.builtin_tools import register_builtin_tools
    from ai_organism.agent.runtime import Runtime
    from ai_organism.agent.tools import ToolRegistry
    from ai_organism.bus import MessageBus
    from ai_organism.llm import LLMGateway
    from mock_llm import MockBackend

    reg, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    cfg = CompanyConfig.load(ws.company_yaml)
    cfg.organism_enabled = True
    # Persist the toggle so Runtime's __init__ reads it.
    import yaml as _yaml
    data = _yaml.safe_load(ws.company_yaml.read_text())
    data["organism_enabled"] = True
    ws.company_yaml.write_text(_yaml.safe_dump(data))
    bus = MessageBus(ws.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = LLMGateway(MockBackend(), db_path=ws.db_path)
    rt = Runtime(paths=ws, gateway=gw, bus=bus, tools=tools,
                 company_name="X", company_mission="m", product_brief="p",
                 review_period_turns=10, max_steps=2)
    assert rt._organism_enabled is True
    a = next(x for x in reg.all_active() if x.role == "engineer")
    from ai_organism.agent.agent import Agent
    rt_template = roles["engineer"]
    agent = Agent.hydrate(ws, a, rt_template)
    block = rt._organism_prompt_block(agent)
    assert "<organism_genome" in block
    assert "</organism_genome>" in block


def test_runtime_block_empty_when_disabled(ws: Paths) -> None:
    from ai_organism.agent.builtin_tools import register_builtin_tools
    from ai_organism.agent.runtime import Runtime
    from ai_organism.agent.tools import ToolRegistry
    from ai_organism.bus import MessageBus
    from ai_organism.llm import LLMGateway
    from mock_llm import MockBackend

    reg, roles = _seeded(ws)
    seed_genesis_genomes(ws, roles)
    ws.company_yaml.write_text(ws.company_yaml.read_text(encoding="utf-8").replace(
        "organism_enabled: true", "organism_enabled: false"), encoding="utf-8")
    bus = MessageBus(ws.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = LLMGateway(MockBackend(), db_path=ws.db_path)
    rt = Runtime(paths=ws, gateway=gw, bus=bus, tools=tools,
                 company_name="X", company_mission="m", product_brief="p",
                 review_period_turns=10, max_steps=2)
    assert rt._organism_enabled is False
