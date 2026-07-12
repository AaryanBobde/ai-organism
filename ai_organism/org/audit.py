"""Auditor: anti-collusion watchdog over the review history.

Reads `audit_log` rows with event='review.peer.blinded' (the private mapping
written by the peer-review tool) joined to the actual `reviews` row. Counts how
many times each (reviewer, reviewee) pair has shown up across all periods and
the average score. Pairs that show up `>=count_threshold` times with an average
score `>=high_threshold` (suspicious praise) or `<=low_threshold` (suspicious
sabotage) are flagged.

Each flag is written back to `audit_log` as event='audit.flag.collusion' and
returned to the caller.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..db import connect
from ..util import read_audit_payload, write_audit


_REVIEW_ID_RE = re.compile(r"review_id=(\d+)")
_REVIEWEE_RE = re.compile(r"reviewee=([\w\-]+)")


@dataclass
class CollusionFlag:
    reviewer_id: str
    reviewee_id: str
    count: int
    avg_score: float
    direction: str  # 'high' | 'low'

    def reason(self) -> str:
        return (
            f"{self.reviewer_id}->{self.reviewee_id}: {self.count} peer reviews, "
            f"avg={self.avg_score:.2f} ({self.direction})"
        )


class Auditor:
    def __init__(
        self,
        db_path: Path,
        *,
        count_threshold: int = 3,
        high_threshold: float = 0.85,
        low_threshold: float = 0.15,
    ) -> None:
        self.db_path = db_path
        self.count_threshold = count_threshold
        self.high_threshold = high_threshold
        self.low_threshold = low_threshold

    def _load_blinded_pairs(self) -> dict[tuple[str, str], list[float]]:
        """(reviewer_id, reviewee_id) -> list of scores."""
        pairs: dict[tuple[str, str], list[float]] = {}
        with connect(self.db_path) as c:
            audits = c.execute(
                "SELECT actor_id, detail FROM audit_log WHERE event='review.peer.blinded'"
            ).fetchall()
            for row in audits:
                reviewer_id = row["actor_id"]
                detail = row["detail"] or ""
                payload = read_audit_payload(detail)
                if isinstance(payload, dict) and "review_id" in payload and "reviewee" in payload:
                    review_id = int(payload["review_id"])
                    reviewee_id = str(payload["reviewee"])
                else:
                    m_id = _REVIEW_ID_RE.search(detail)
                    m_to = _REVIEWEE_RE.search(detail)
                    if not m_id or not m_to:
                        continue
                    review_id = int(m_id.group(1))
                    reviewee_id = m_to.group(1)
                if not reviewer_id:
                    continue
                rev = c.execute(
                    "SELECT score FROM reviews WHERE id=?", (review_id,)
                ).fetchone()
                if rev is None or rev["score"] is None:
                    continue
                pairs.setdefault((reviewer_id, reviewee_id), []).append(float(rev["score"]))
        return pairs

    def scan_peer_collusion(self) -> list[CollusionFlag]:
        flags: list[CollusionFlag] = []
        pairs = self._load_blinded_pairs()
        for (reviewer_id, reviewee_id), scores in pairs.items():
            if len(scores) < self.count_threshold:
                continue
            avg = sum(scores) / len(scores)
            if avg >= self.high_threshold:
                flags.append(CollusionFlag(reviewer_id, reviewee_id, len(scores), avg, "high"))
            elif avg <= self.low_threshold:
                flags.append(CollusionFlag(reviewer_id, reviewee_id, len(scores), avg, "low"))
        if flags:
            with connect(self.db_path) as c:
                for f in flags:
                    write_audit(
                        c, event="audit.flag.collusion", actor_id=f.reviewer_id,
                        payload={
                            "reviewer_id": f.reviewer_id, "reviewee_id": f.reviewee_id,
                            "count": f.count, "avg_score": f.avg_score, "direction": f.direction,
                        },
                    )
        return flags
