"""Org chart in SQLite. The Founder isn't an agent row — they're external."""
from __future__ import annotations

import gc
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from ..db import connect
from ..util import now_iso, transaction, write_audit


def _slug(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", name.strip().lower()).strip("-")
    return s or "agent"


@dataclass
class AgentRecord:
    id: str
    name: str
    role: str
    rank: int
    manager_id: str | None
    status: str
    hire_date: str
    fire_date: str | None = None


@dataclass
class Vacancy:
    id: int
    role: str
    rank: int
    manager_id: str | None
    opened_ts: str
    opened_reason: str | None
    filled_by: str | None
    filled_ts: str | None


class OrgRegistry:
    def __init__(self, db_path: Path, *, marketplace_enabled: bool = False) -> None:
        self.db_path = db_path
        self.marketplace_enabled = marketplace_enabled

    def hire(self, name: str, role: str, rank: int, manager_id: str | None = None) -> AgentRecord:
        agent_id = _slug(name)
        with connect(self.db_path) as c:
            if manager_id is not None:
                mrow = c.execute(
                    "SELECT status FROM agents WHERE id=?", (manager_id,)
                ).fetchone()
                if mrow is None:
                    raise ValueError(f"manager_id {manager_id!r} does not exist")
                if mrow["status"] != "active":
                    raise ValueError(
                        f"manager_id {manager_id!r} is not active (status={mrow['status']})"
                    )
            base = agent_id
            n = 2
            while c.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone():
                agent_id = f"{base}-{n}"
                n += 1
            with transaction(c):
                c.execute(
                    "INSERT INTO agents (id, name, role, rank, manager_id, status, hire_date) "
                    "VALUES (?, ?, ?, ?, ?, 'active', ?)",
                    (agent_id, name, role, rank, manager_id, now_iso()),
                )
                c.execute("INSERT OR IGNORE INTO scheduler_state (agent_id) VALUES (?)", (agent_id,))
                write_audit(
                    c, event="hire", actor_id=None,
                    payload={"agent_id": agent_id, "role": role, "rank": rank,
                             "manager_id": manager_id, "name": name},
                )
        rec = self.get(agent_id)
        assert rec is not None
        return rec

    def fire(self, agent_id: str, reason: str = "") -> None:
        """Mark an agent as fired and cancel any vacancies they currently manage.

        Reports stay attached (caller is responsible for re-parenting); see
        `archive` and `PromotionEngine._do_fire` for the full eviction flow.
        """
        with connect(self.db_path) as c:
            with transaction(c):
                c.execute(
                    "UPDATE agents SET status='fired', fire_date=? WHERE id=?",
                    (now_iso(), agent_id),
                )
                cancelled = c.execute(
                    "SELECT id FROM vacancies WHERE manager_id=? AND filled_by IS NULL",
                    (agent_id,),
                ).fetchall()
                if cancelled:
                    c.execute(
                        "UPDATE vacancies SET filled_ts=?, opened_reason=COALESCE(opened_reason,'') || ' [cancelled: manager fired]' "
                        "WHERE manager_id=? AND filled_by IS NULL",
                        (now_iso(), agent_id),
                    )
                write_audit(
                    c, event="fire", actor_id=None,
                    payload={"agent_id": agent_id, "reason": reason,
                             "cancelled_vacancies": [int(r["id"]) for r in cancelled]},
                )

    def archive(self, paths, agent_id: str, reason: str = "") -> Path | None:
        """Move per-agent state under data/archive/<id>/, mark status='fired'.

        The status flip + filesystem move + audit row are committed together
        when possible; the file move itself is best-effort on Windows due to
        sqlite3 file handles. Returns the archive path (or None).

        If `self.marketplace_enabled`, an estate row is opened so
        a successor agent can adopt the predecessor's episodic log.
        """
        # Snapshot role BEFORE firing flips status so the estate carries the
        # right role even if downstream code re-classifies.
        rec_before = self.get(agent_id)
        # Status flip is its own transaction (already atomic).
        self.fire(agent_id, reason or "archived")
        src = paths.agent_dir(agent_id)
        archive_root = paths.data_dir / "archive"
        archive_root.mkdir(parents=True, exist_ok=True)
        dst = archive_root / agent_id
        if not src.exists():
            with connect(self.db_path) as c:
                write_audit(c, event="archive", actor_id=None,
                            payload={"agent_id": agent_id, "skipped": "src missing"})
            if self.marketplace_enabled and rec_before is not None:
                from .estates import open_estate
                open_estate(db_path=self.db_path, fired_agent_id=agent_id,
                            role=rec_before.role, archive_path=None)
            return None
        if dst.exists():
            shutil.rmtree(dst)
        # Best-effort: release any lingering sqlite handles before moving.
        gc.collect()
        shutil.move(str(src), str(dst))
        with connect(self.db_path) as c:
            write_audit(c, event="archive", actor_id=None,
                        payload={"agent_id": agent_id, "dst": str(dst)})
        if self.marketplace_enabled and rec_before is not None:
            from .estates import open_estate
            open_estate(db_path=self.db_path, fired_agent_id=agent_id,
                        role=rec_before.role, archive_path=dst)
        return dst

    def set_manager(self, agent_id: str, manager_id: str | None) -> None:
        with connect(self.db_path) as c:
            c.execute("UPDATE agents SET manager_id=? WHERE id=?", (manager_id, agent_id))

    def set_rank(self, agent_id: str, rank: int) -> None:
        with connect(self.db_path) as c:
            with transaction(c):
                c.execute("UPDATE agents SET rank=? WHERE id=?", (rank, agent_id))
                write_audit(c, event="rerank", actor_id=None,
                            payload={"agent_id": agent_id, "rank": rank})

    def set_role(self, agent_id: str, role: str, rank: int) -> None:
        with connect(self.db_path) as c:
            with transaction(c):
                c.execute("UPDATE agents SET role=?, rank=? WHERE id=?", (role, rank, agent_id))
                write_audit(c, event="reclass", actor_id=None,
                            payload={"agent_id": agent_id, "role": role, "rank": rank})

    def reassign_reports(self, from_id: str, to_id: str | None) -> int:
        with connect(self.db_path) as c:
            with transaction(c):
                cur = c.execute(
                    "UPDATE agents SET manager_id=? WHERE manager_id=? AND status='active'",
                    (to_id, from_id),
                )
                n = cur.rowcount or 0
                if n:
                    write_audit(c, event="reassign", actor_id=None,
                                payload={"from": from_id, "to": to_id, "count": n})
            return n

    # ---- vacancies ----

    def open_vacancy(
        self, *, role: str, rank: int, manager_id: str | None, reason: str = ""
    ) -> int:
        with connect(self.db_path) as c:
            with transaction(c):
                cur = c.execute(
                    "INSERT INTO vacancies (role, rank, manager_id, opened_ts, opened_reason) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (role, rank, manager_id, now_iso(), reason or None),
                )
                vid = int(cur.lastrowid)
                write_audit(c, event="vacancy.open", actor_id=None,
                            payload={"vacancy_id": vid, "role": role, "rank": rank,
                                     "manager_id": manager_id, "reason": reason})
                return vid

    def list_vacancies(self, *, open_only: bool = True) -> list[Vacancy]:
        sql = "SELECT * FROM vacancies"
        if open_only:
            sql += " WHERE filled_by IS NULL AND filled_ts IS NULL"
        sql += " ORDER BY id"
        with connect(self.db_path) as c:
            rows = c.execute(sql).fetchall()
        return [Vacancy(**dict(r)) for r in rows]

    def fill_vacancy(self, vacancy_id: int, agent_id: str) -> None:
        with connect(self.db_path) as c:
            with transaction(c):
                c.execute(
                    "UPDATE vacancies SET filled_by=?, filled_ts=? WHERE id=? AND filled_by IS NULL",
                    (agent_id, now_iso(), vacancy_id),
                )
                write_audit(c, event="vacancy.fill", actor_id=None,
                            payload={"vacancy_id": vacancy_id, "agent_id": agent_id})

    def get(self, agent_id: str) -> AgentRecord | None:
        with connect(self.db_path) as c:
            row = c.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
            return AgentRecord(**dict(row)) if row else None

    def all_active(self) -> list[AgentRecord]:
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT * FROM agents WHERE status='active' ORDER BY rank, hire_date"
            ).fetchall()
        return [AgentRecord(**dict(r)) for r in rows]

    def reports_of(self, agent_id: str) -> list[AgentRecord]:
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT * FROM agents WHERE manager_id=? AND status='active' ORDER BY rank",
                (agent_id,),
            ).fetchall()
        return [AgentRecord(**dict(r)) for r in rows]

    def chart(self) -> str:
        agents = self.all_active()
        by_mgr: dict[str | None, list[AgentRecord]] = {}
        for a in agents:
            by_mgr.setdefault(a.manager_id, []).append(a)

        lines: list[str] = ["Founder (human)"]

        def render(parent_id: str | None, indent: int) -> None:
            for child in by_mgr.get(parent_id, []):
                pad = "    " * indent + "└── "
                lines.append(f"{pad}{child.name}  [{child.role}, rank {child.rank}, id={child.id}]")
                render(child.id, indent + 1)

        render(None, 1)
        return "\n".join(lines)
