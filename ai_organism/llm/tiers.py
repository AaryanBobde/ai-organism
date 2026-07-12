"""Model tiers — brain size vs. energy.

A tier binds a slice of the org chart (a rank band) to a specific
provider/model, with a metabolic ``cost_multiplier`` expressing how much more
"energy" a token from that brain costs. The CEO can think on a frontier model
while interns run on a cheap local one; because tiers are keyed by rank,
a promotion literally upgrades an agent's brain (and a demotion downgrades it).

Configured in ``company.yaml``::

    model_tiers:
      - name: frontier
        provider: anthropic
        model: claude-opus-4-8
        max_rank: 2          # ranks 1..2 think on this
        cost_multiplier: 12.0
      - name: economy
        provider: ollama
        model: llama3.2
        max_rank: 10
        cost_multiplier: 1.0

Resolution: tiers are sorted by ``max_rank``; an agent uses the first tier
whose ``max_rank`` >= its rank. A role template may pin a tier by name via
``model_tier:`` (overrides the rank band). No tiers configured — or no tier
covering the agent's rank — means the default gateway backend (legacy).

API keys are never stored here: each tier's key resolves exactly like the
Settings page does — the saved dashboard key when the provider matches, else
the per-provider key store (dashboard → Settings → Model tiers), else the
provider's ``key_env`` environment variable.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TierSpec:
    name: str
    provider: str
    model: str = ""
    base_url: str = ""
    max_rank: int = 10
    cost_multiplier: float = 1.0


def tier_specs_from_config(cfg) -> list[TierSpec]:
    """Validate + normalize ``CompanyConfig.model_tiers`` into sorted specs.

    Unknown providers are skipped with a warning rather than raising, so a
    typo in one tier can't brick the whole company at startup — affected
    ranks simply fall back to the default backend.
    """
    from .providers import get_provider

    specs: list[TierSpec] = []
    seen: set[str] = set()
    for t in list(getattr(cfg, "model_tiers", None) or []):
        name = (getattr(t, "name", "") or "").strip()
        provider = (getattr(t, "provider", "") or "").strip().lower()
        if not name or name in seen:
            logger.warning("model tier with missing/duplicate name skipped: %r", name)
            continue
        if get_provider(provider) is None:
            logger.warning(
                "model tier %r names unknown provider %r; skipped "
                "(its ranks fall back to the default backend)", name, provider)
            continue
        seen.add(name)
        specs.append(TierSpec(
            name=name,
            provider=provider,
            model=(getattr(t, "model", "") or "").strip(),
            base_url=(getattr(t, "base_url", "") or "").strip(),
            max_rank=max(1, int(getattr(t, "max_rank", 10) or 10)),
            cost_multiplier=max(0.0, float(getattr(t, "cost_multiplier", 1.0) or 1.0)),
        ))
    specs.sort(key=lambda s: s.max_rank)
    return specs


def tier_for(specs: list[TierSpec], *, rank: int, role_tier: str = "") -> TierSpec | None:
    """The tier an agent thinks on: role pin (by name) beats the rank band."""
    if not specs:
        return None
    if role_tier:
        for s in specs:
            if s.name == role_tier:
                return s
    for s in specs:  # sorted by max_rank — smallest covering band wins
        if rank <= s.max_rank:
            return s
    return None


def cost_multiplier_for(specs: list[TierSpec], tier_name: str | None) -> float:
    """Metabolic weight for a token spent on ``tier_name`` (1.0 = baseline)."""
    if tier_name:
        for s in specs:
            if s.name == tier_name:
                return s.cost_multiplier
    return 1.0


def build_tier_backend(spec: TierSpec, db_path: Path | None):
    """Build the backend for one tier, resolving its key like the Settings UI.

    Key precedence: saved dashboard key (same provider) → provider ``key_env``.
    """
    from .gateway import build_backend_from_resolved
    from .settings import resolve_for_form

    resolved = resolve_for_form(db_path, spec.provider, base_url=spec.base_url)
    if spec.model:
        resolved = replace(resolved, model=spec.model)
    return build_backend_from_resolved(resolved)


def tier_backend_factories(specs: list[TierSpec], db_path: Path | None) -> dict:
    """Lazy per-tier backend factories for the gateway (built on first use)."""
    return {
        s.name: (lambda spec=s: build_tier_backend(spec, db_path))
        for s in specs
    }
