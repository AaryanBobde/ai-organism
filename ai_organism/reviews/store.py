"""Low-level writer/reader for the `reviews` table."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..db import connect


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass
class ReviewRow:
    id: int
    ts: str
    reviewer_id: str | None
    reviewee_id: str
    period: str
    kind: str
    score: float | None
    rubric: str | None
    notes: str | None


VALID_KINDS = ("manager", "peer", "outcome", "self")


def _clamp01(x: float) -> float:
    if x < 0:
        return 0.0
    if x > 1:
        return 1.0
    return float(x)


class ReviewStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def record(
        self,
        *,
        reviewer_id: str | None,
        reviewee_id: str,
        period: str,
        kind: str,
        score: float | None,
        rubric: str | None = None,
        notes: str | None = None,
    ) -> int:
        if kind not in VALID_KINDS:
            raise ValueError(f"kind must be one of {VALID_KINDS}, got {kind!r}")
        if score is not None:
            score = _clamp01(score)
        with connect(self.db_path) as c:
            cur = c.execute(
                "INSERT INTO reviews (ts, reviewer_id, reviewee_id, period, kind, score, rubric, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (_now(), reviewer_id, reviewee_id, period, kind, score, rubric, notes),
            )
            return int(cur.lastrowid)

    def list_for(
        self,
        *,
        reviewee_id: str | None = None,
        period: str | None = None,
        kind: str | None = None,
    ) -> list[ReviewRow]:
        clauses: list[str] = []
        params: list = []
        if reviewee_id is not None:
            clauses.append("reviewee_id=?")
            params.append(reviewee_id)
        if period is not None:
            clauses.append("period=?")
            params.append(period)
        if kind is not None:
            clauses.append("kind=?")
            params.append(kind)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM reviews {where} ORDER BY id"
        with connect(self.db_path) as c:
            rows = c.execute(sql, tuple(params)).fetchall()
        return [ReviewRow(**dict(r)) for r in rows]

    def reviewer_has_reviewed(
        self, *, reviewer_id: str, reviewee_id: str, period: str, kind: str
    ) -> bool:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT 1 FROM reviews WHERE reviewer_id=? AND reviewee_id=? "
                "AND period=? AND kind=? LIMIT 1",
                (reviewer_id, reviewee_id, period, kind),
            ).fetchone()
            return row is not None
