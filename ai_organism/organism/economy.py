"""The internal energy economy — metabolism with consequences.

Every agent carries an **energy balance** (denominated in tokens) recorded as
an append-only ledger:

* **Seed** — an agent is granted ``seed_energy`` the first time the ledger
  sees it (its packed lunch on day one).
* **Turns burn energy** — after every turn the agent is debited
  ``tokens × tier cost multiplier`` (a frontier brain eats more per token
  than a local one; see :mod:`ai_organism.llm.tiers`).
* **Bounties move energy** — a task may carry a bounty. An *agent* creator
  escrows it from their own balance at creation (clamped to what they have),
  so bounty-farming inside the org is zero-sum; the **Founder mints** —
  founder-created bounties are the organism's only energy inflow, the way
  sunlight enters a food chain. Closing ``done`` pays the bounty to the
  owner; ``abandoned`` refunds the escrow to the creator.
* **Grants** — the Founder can feed any agent directly
  (``ai-organism economy grant``).

Starvation is selection: an agent whose balance falls below
``starvation_threshold`` becomes a fire candidate at the period close —
still filtered through population dynamics (extinction floor, niche
protection, mortality budget), so a lean quarter thins the herd without
wiping the company.

Opt-in via ``economy.enabled`` in company.yaml (it changes selection
semantics, like ``organism_enabled`` / ``speciation_enabled``).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from ..db import connect
from ..util import now_iso, transaction, write_audit

logger = logging.getLogger(__name__)

# Ledger reasons.
SEED = "seed"        # first-sight grant of seed_energy
TURN = "turn"        # metabolic cost of a turn (tokens × tier multiplier)
ESCROW = "escrow"    # bounty held back from an agent creator at task.create
REFUND = "refund"    # escrow returned to the creator on abandon
BOUNTY = "bounty"    # bounty paid to the owner on done
GRANT = "grant"      # founder feeding an agent directly


@dataclass
class EnergyBalance:
    agent_id: str
    balance: float
    earned: float   # lifetime credits excluding the seed
    burned: float   # lifetime turn debits (as a positive number)


class EnergyLedger:
    def __init__(self, db_path: Path, *, seed_energy: int = 20_000) -> None:
        self.db_path = db_path
        self.seed_energy = max(0, int(seed_energy))

    # ---- internals ----

    def _seed_if_new(self, c, agent_id: str) -> None:
        """First sight of an agent → credit its seed ration (idempotent)."""
        row = c.execute(
            "SELECT 1 FROM energy_ledger WHERE agent_id=? LIMIT 1", (agent_id,)
        ).fetchone()
        if row is None and self.seed_energy > 0:
            c.execute(
                "INSERT INTO energy_ledger (ts, agent_id, delta, reason, ref) "
                "VALUES (?, ?, ?, ?, NULL)",
                (now_iso(), agent_id, float(self.seed_energy), SEED),
            )

    def _post(self, c, agent_id: str, delta: float, reason: str,
              ref: str | None) -> None:
        self._seed_if_new(c, agent_id)
        c.execute(
            "INSERT INTO energy_ledger (ts, agent_id, delta, reason, ref) "
            "VALUES (?, ?, ?, ?, ?)",
            (now_iso(), agent_id, float(delta), reason, ref),
        )

    # ---- writes ----

    def charge_turn(self, agent_id: str, *, tokens: int,
                    multiplier: float = 1.0, turn_id: int | None = None) -> float:
        """Debit the metabolic cost of a turn. Returns the (positive) cost."""
        cost = max(0.0, float(tokens) * max(0.0, float(multiplier)))
        with connect(self.db_path) as c:
            with transaction(c):
                self._post(c, agent_id, -cost, TURN,
                           str(turn_id) if turn_id is not None else None)
        return cost

    def escrow_bounty(self, creator_id: str | None, *, amount: int,
                      task_id: str) -> int:
        """Hold a bounty back at task creation. Returns the escrowed amount.

        Founder (``creator_id is None``) mints: nothing is debited and the
        full amount stands. An agent creator is debited, clamped to their
        available balance — you cannot promise energy you don't have.
        """
        amount = max(0, int(amount))
        if amount == 0:
            return 0
        if creator_id is None:
            return amount
        with connect(self.db_path) as c:
            with transaction(c):
                self._seed_if_new(c, creator_id)
                row = c.execute(
                    "SELECT COALESCE(SUM(delta),0) AS b FROM energy_ledger "
                    "WHERE agent_id=?", (creator_id,)).fetchone()
                available = max(0.0, float(row["b"] or 0.0))
                escrowed = int(min(float(amount), available))
                if escrowed > 0:
                    self._post(c, creator_id, -float(escrowed), ESCROW, task_id)
        return escrowed

    def settle_task(self, *, task_id: str, status: str, bounty: int,
                    owner_id: str | None, creator_id: str | None) -> str:
        """Settle a closed task's bounty. Returns a short human note ('' = none).

        done → pay the owner; abandoned → refund the (agent) creator's escrow.
        Idempotence rides on task closure being one-shot (`TaskRegistry.close`
        returns nothing for an already-terminal task, so we're called once).
        """
        bounty = max(0, int(bounty))
        if bounty == 0:
            return ""
        if status == "done" and owner_id:
            with connect(self.db_path) as c:
                with transaction(c):
                    self._post(c, owner_id, float(bounty), BOUNTY, task_id)
                    write_audit(c, event="economy.bounty.paid", actor_id=None,
                                payload={"task_id": task_id, "to": owner_id,
                                         "amount": bounty})
            return f" [bounty {bounty:,} → {owner_id}]"
        if status == "abandoned" and creator_id:
            with connect(self.db_path) as c:
                with transaction(c):
                    self._post(c, creator_id, float(bounty), REFUND, task_id)
                    write_audit(c, event="economy.bounty.refunded", actor_id=None,
                                payload={"task_id": task_id, "to": creator_id,
                                         "amount": bounty})
            return f" [bounty {bounty:,} refunded to {creator_id}]"
        return ""

    def grant(self, agent_id: str, *, amount: int, by: str = "founder") -> None:
        with connect(self.db_path) as c:
            with transaction(c):
                self._post(c, agent_id, float(max(0, int(amount))), GRANT, None)
                write_audit(c, event="economy.grant", actor_id=by,
                            payload={"agent_id": agent_id, "amount": int(amount)})

    # ---- reads ----

    def balance(self, agent_id: str) -> float:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT COALESCE(SUM(delta),0) AS b FROM energy_ledger "
                "WHERE agent_id=?", (agent_id,)).fetchone()
        b = float(row["b"] or 0.0)
        # An agent the ledger has never seen still has its seed coming.
        if b == 0.0:
            with connect(self.db_path) as c:
                seen = c.execute(
                    "SELECT 1 FROM energy_ledger WHERE agent_id=? LIMIT 1",
                    (agent_id,)).fetchone()
            if seen is None:
                return float(self.seed_energy)
        return b

    def balances(self) -> list[EnergyBalance]:
        """Per-agent balances for every agent the ledger has seen."""
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT agent_id, COALESCE(SUM(delta),0) AS balance, "
                "COALESCE(SUM(CASE WHEN delta>0 AND reason!=? THEN delta END),0) AS earned, "
                "COALESCE(SUM(CASE WHEN reason=? THEN -delta END),0) AS burned "
                "FROM energy_ledger GROUP BY agent_id",
                (SEED, TURN),
            ).fetchall()
        return [EnergyBalance(agent_id=r["agent_id"],
                              balance=float(r["balance"] or 0.0),
                              earned=float(r["earned"] or 0.0),
                              burned=float(r["burned"] or 0.0))
                for r in rows]

    def starving(self, *, threshold: float) -> list[tuple[str, float]]:
        """Agents whose balance sits below ``threshold`` (worst first)."""
        out = [(b.agent_id, b.balance) for b in self.balances()
               if b.balance < float(threshold)]
        out.sort(key=lambda t: t[1])
        return out
