"""The Learning Organism.

Three intertwined feedback loops layered on top of the existing org:

* **Genomes** (``genome.py``) — versioned role DNA. Every active agent runs
  on a Genome whose sections (principles, heuristics, antipatterns, focus,
  tone) compose its system prompt. Genomes are created by *breeding*
  (crossover + mutation) from the top-fitness genomes of the same role
  whenever a vacancy is filled.

* **Skill cards** (``skills.py``) — distilled, evidence-backed "how to"
  records mined from tasks closed with sibling-verified high eval scores.
  New hires inherit them; agents can search/use/propose them at runtime.

* **Playbooks** (``playbook.py``) — once-per-period markdown summaries that
  fold the period's wins and skill cards into the prompt of every agent
  in the role.

The orchestrator is :class:`engine.Organism`; the public CLI is
``ai-organism organism tick`` (idempotent per period).
"""
from .config import OrganismConfig, organism_config_from_company
from .engine import Organism
from .genome import Genome, GenomeStore, render_system_prompt
from .playbook import Playbook, PlaybookStore
from .selection import compute_fitness, top_elites_by_role
from .skills import SkillCard, SkillStore

__all__ = [
    "Genome",
    "GenomeStore",
    "Organism",
    "OrganismConfig",
    "Playbook",
    "PlaybookStore",
    "SkillCard",
    "SkillStore",
    "compute_fitness",
    "organism_config_from_company",
    "render_system_prompt",
    "top_elites_by_role",
]
