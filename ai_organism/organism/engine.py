"""Organism — orchestrates the three learning loops.

Public entry point: ``Organism.tick(period)``. Each tick is idempotent
per ``(period, kind, target_id)`` via the ``organism_events`` table.

A single tick performs (in order):

1. **mine_skill**: scan tasks closed in the period with verified high
   eval scores and turn each into / update a SkillCard.
2. **update_playbook**: regenerate the per-role playbook from the
   refreshed skill library and store a versioned history row.
3. **breed_genome**: for every currently-open vacancy (i.e. every fire
   that didn't have a fresh genome bred yet), produce a child genome
   and stash it as ``status='active'`` ready for the next
   ``fill_open_vacancies``.

Note: actual *assignment* of a genome to a new agent happens in
``PromotionEngine.fill_open_vacancies`` so that genome creation and
agent hire stay atomic with the rest of the hire flow.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..db import connect
from ..util import now_iso, transaction, write_audit
from .config import OrganismConfig
from .genome import Genome, GenomeStore
from .mutation import crossover, mutate
from .playbook import PlaybookStore, generate_playbook
from .selection import top_elites_by_role
from .skills import SkillStore, mine_period, top_lessons


@dataclass
class TickReport:
    period: str
    skills_mined: int = 0
    playbooks_updated: list[str] = field(default_factory=list)
    genomes_bred: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period,
            "skills_mined": self.skills_mined,
            "playbooks_updated": list(self.playbooks_updated),
            "genomes_bred": list(self.genomes_bred),
            "notes": list(self.notes),
        }


class Organism:
    def __init__(
        self,
        *,
        paths,
        config: OrganismConfig | None = None,
    ) -> None:
        self.paths = paths
        self.db_path: Path = paths.db_path
        self.config = config or OrganismConfig()
        self.genomes = GenomeStore(self.db_path)
        self.skills = SkillStore(self.db_path)
        self.playbooks = PlaybookStore(self.db_path)

    # ---- helpers ----

    def _already(self, period: str, kind: str, target_id: str) -> bool:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT 1 FROM organism_events "
                "WHERE period=? AND kind=? AND target_id=? LIMIT 1",
                (period, kind, target_id),
            ).fetchone()
        return row is not None

    def _record(self, period: str, kind: str, target_id: str,
                detail: str = "") -> None:
        with connect(self.db_path) as c:
            with transaction(c):
                c.execute(
                    "INSERT OR IGNORE INTO organism_events "
                    "(period, kind, target_id, ts, detail) VALUES (?, ?, ?, ?, ?)",
                    (period, kind, target_id, now_iso(), detail),
                )

    def _active_roles(self) -> list[str]:
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT DISTINCT role FROM agents WHERE status='active'"
            ).fetchall()
        return [r["role"] for r in rows]

    # ---- skill mining ----

    def mine_skills(self, period: str) -> int:
        if not self.config.enabled:
            return 0
        cards = mine_period(
            self.db_path, period=period,
            min_eval_score=self.config.min_eval_score,
        )
        return len(cards)

    # ---- playbooks ----

    def update_playbooks(self, period: str) -> list[str]:
        if not self.config.enabled:
            return []
        updated: list[str] = []
        for role in sorted(set(self._active_roles())):
            target_id = role
            if self._already(period, "update_playbook", target_id):
                continue
            body = generate_playbook(
                self.db_path, role=role, period=period,
                top_k=self.config.playbook_top_k,
            )
            self.playbooks.write(role=role, body_md=body, period=period)
            self._record(period, "update_playbook", target_id,
                         detail=f"len={len(body)}")
            updated.append(role)
        return updated

    # ---- breeding ----

    def breed_for_role(
        self, *, role: str, period: str, key: str | int,
        note: str | None = None,
    ) -> Genome | None:
        """Produce a fresh child genome for `role`. Returns None if no
        canonical genome exists yet (caller should seed one first)."""
        if not self.config.enabled:
            return None
        elites = top_elites_by_role(
            self.db_path, role=role, period=period, limit=2,
        )
        # Prefer using elites' assigned genomes; fall back to canonical.
        parent_a: Genome | None = None
        parent_b: Genome | None = None
        if elites:
            parent_a = self.genomes.for_agent(elites[0].agent_id)
        if len(elites) >= 2:
            parent_b = self.genomes.for_agent(elites[1].agent_id)

        canonical = self.genomes.canonical(role)
        if canonical is None:
            # No genome yet — seed genesis so the very first hire has DNA.
            canonical = self.genomes.seed_genesis(
                role, section_cap=self.config.section_cap,
            )

        if parent_a is None:
            parent_a = canonical
        if parent_b is None:
            parent_b = canonical
        # When both parents collapse to canonical, generation stays the same
        # and crossover degenerates to a (mutated) clone — still valuable
        # because mutation injects skill lessons.

        f_a = (parent_a.fitness if parent_a.fitness is not None
               else (elites[0].fitness if elites else 0.5))
        f_b = (parent_b.fitness if parent_b.fitness is not None
               else (elites[1].fitness if len(elites) >= 2 else f_a))

        child_sections = crossover(
            parent_a_sections=parent_a.sections,
            parent_b_sections=parent_b.sections,
            fitness_a=f_a, fitness_b=f_b,
            role=role, period=period, key=key,
            section_cap=self.config.section_cap,
        )
        skill_lessons = top_lessons(
            self.db_path, role,
            limit=max(2, self.config.skill_top_k),
        )
        # Adaptive mutation: read the role's genetic diversity + fitness trend and
        # turn convergence/stagnation into a higher mutation rate (explore), or
        # diversity + improvement into a lower one (exploit). Falls back to the
        # fixed baseline when disabled.
        mut_prob = self.config.mutation_prob
        mut_strength = 0.0
        diversity = None
        stagnating = False
        if getattr(self.config, "adaptive_mutation", False):
            from .diversity import (adaptive_mutation, fitness_stagnating,
                                    genome_diversity)
            diversity = genome_diversity(self.db_path, role).diversity
            stagnating = fitness_stagnating(self.db_path, role)
            mut_prob, mut_strength = adaptive_mutation(
                diversity,
                base=self.config.mutation_prob,
                lo=self.config.mutation_prob_min,
                hi=self.config.mutation_prob_max,
                target=self.config.diversity_target,
                gain=self.config.diversity_gain,
                stagnating=stagnating,
                stagnation_boost=self.config.stagnation_boost,
            )
        child_sections = mutate(
            child_sections,
            role=role, period=period, key=key,
            skill_lessons=skill_lessons,
            antipattern_lessons=None,
            section_cap=self.config.section_cap,
            mutation_prob=mut_prob,
            strength=mut_strength,
        )

        new_gen = max(parent_a.generation, parent_b.generation) + 1
        child = self.genomes.create(
            role=role,
            sections=child_sections,
            generation=new_gen,
            parent_a=parent_a.id,
            parent_b=(parent_b.id if parent_b.id != parent_a.id else None),
            section_cap=self.config.section_cap,
            note=note or f"bred at {period}",
        )
        with connect(self.db_path) as c:
            write_audit(c, event="organism.breed", actor_id=None,
                        payload={"role": role, "period": period,
                                 "child_id": child.id,
                                 "parent_a": parent_a.id,
                                 "parent_b": parent_b.id,
                                 "elites": [e.agent_id for e in elites],
                                 "mutation_prob": round(mut_prob, 3),
                                 "mutation_strength": round(mut_strength, 3),
                                 "diversity": (None if diversity is None
                                               else round(diversity, 3)),
                                 "stagnating": stagnating})
        return child

    def breed_for_open_vacancies(self, period: str) -> list[int]:
        if not self.config.enabled:
            return []
        from ..org.registry import OrgRegistry
        reg = OrgRegistry(self.db_path)
        bred: list[int] = []
        for v in reg.list_vacancies(open_only=True):
            target_id = f"vacancy:{v.id}"
            if self._already(period, "breed_genome", target_id):
                continue
            child = self.breed_for_role(
                role=v.role, period=period, key=f"vacancy-{v.id}",
                note=f"pre-bred for vacancy #{v.id} ({period})",
            )
            if child is None:
                continue
            self._record(period, "breed_genome", target_id,
                         detail=f"genome_id={child.id} role={v.role}")
            bred.append(child.id)
        return bred

    # ---- single tick ----

    def tick(self, period: str) -> TickReport:
        report = TickReport(period=period)
        if not self.config.enabled:
            report.notes.append("organism disabled (config.organism_enabled=False)")
            return report
        # 0) Ensure every active role has a genesis genome.
        for role in self._active_roles():
            if self.genomes.canonical(role) is None:
                self.genomes.seed_genesis(
                    role, section_cap=self.config.section_cap,
                )
                report.notes.append(f"seeded genesis for {role}")
        # 1) Mine skills.
        report.skills_mined = self.mine_skills(period)
        # 2) Update playbooks.
        report.playbooks_updated = self.update_playbooks(period)
        # 3) Pre-breed for any open vacancies.
        report.genomes_bred = self.breed_for_open_vacancies(period)
        with connect(self.db_path) as c:
            write_audit(c, event="organism.tick", actor_id=None,
                        payload=report.to_dict())
        return report
