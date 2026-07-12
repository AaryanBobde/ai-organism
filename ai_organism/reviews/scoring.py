"""Composite scoring.

Documented weights (sum to 1.0):
  outcomes        0.40
  manager_review  0.25
  peer_review     0.20
  reports_growth  0.15
  founder_eval    0.00  (default; recommended >= 0.30 for ground truth)

When a component is missing, its weight is redistributed proportionally so
the remaining weights still sum to 1.0.

Notes:
  * weights and `min_components` are configurable via `company.yaml`
    (composite_weights, min_composite_components).
  * If `len(present) < min_components`, score is None (insufficient signal —
    no promote/fire action will be taken).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .kpis import KPICollector
from .store import ReviewStore

# Legacy constant kept for tests / back-compat. Production code reads from
# CompanyConfig.composite_weights via composite_score(weights=...).
COMPOSITE_WEIGHTS: dict[str, float] = {
    "outcomes": 0.40,
    "manager_review": 0.25,
    "peer_review": 0.20,
    "reports_growth": 0.15,
}


@dataclass
class CompositeBreakdown:
    agent_id: str
    period: str
    components: dict[str, float | None]
    weights_used: dict[str, float]
    score: float | None


def _avg(xs: list[float]) -> float | None:
    if not xs:
        return None
    return sum(xs) / len(xs)


def composite_score(
    *,
    db_path: Path,
    agent_id: str,
    period: str,
    weights: dict[str, float] | None = None,
    min_components: int = 1,
) -> CompositeBreakdown:
    kpis = KPICollector(db_path)
    reviews = ReviewStore(db_path)
    w: dict[str, float] = dict(weights) if weights else dict(COMPOSITE_WEIGHTS)
    # Make founder_eval a known component even when caller passes legacy weights.
    w.setdefault("founder_eval", 0.0)

    outcomes = kpis.get(agent_id=agent_id, period=period, metric="outcomes")
    reports = kpis.get(agent_id=agent_id, period=period, metric="reports_growth")
    founder_eval = kpis.get(agent_id=agent_id, period=period, metric="founder_eval")

    mgr_rows = reviews.list_for(reviewee_id=agent_id, period=period, kind="manager")
    peer_rows = reviews.list_for(reviewee_id=agent_id, period=period, kind="peer")
    manager_score = _avg([r.score for r in mgr_rows if r.score is not None])
    peer_score = _avg([r.score for r in peer_rows if r.score is not None])

    components: dict[str, float | None] = {
        "outcomes": outcomes,
        "manager_review": manager_score,
        "peer_review": peer_score,
        "reports_growth": reports,
        "founder_eval": founder_eval,
    }

    # Only consider components with weight > 0 *and* a present value.
    present = {k: v for k, v in components.items() if v is not None and w.get(k, 0.0) > 0.0}
    if not present or len(present) < max(1, int(min_components)):
        return CompositeBreakdown(agent_id, period, components, {}, None)

    base_total = sum(w[k] for k in present)
    weights_used = {k: w[k] / base_total for k in present}
    score = sum(weights_used[k] * v for k, v in present.items())
    return CompositeBreakdown(agent_id, period, components, weights_used, score)
