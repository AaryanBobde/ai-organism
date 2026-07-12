"""Runtime control state.

A tiny key/value table backs the Founder's pause / resume / shutdown buttons.
The scheduler consults this on every tick so a single SQL `UPDATE` from any
process pauses the whole company.
"""
from __future__ import annotations

from pathlib import Path

from .db import connect


PAUSED = "paused"
SHUTDOWN = "shutdown_requested"


class ControlState:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    # ---- low-level kv ----

    def get(self, key: str, default: str | None = None) -> str | None:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT value FROM runtime_state WHERE key=?", (key,)
            ).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: str | None) -> None:
        with connect(self.db_path) as c:
            if value is None:
                c.execute("DELETE FROM runtime_state WHERE key=?", (key,))
            else:
                c.execute(
                    "INSERT INTO runtime_state (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )

    # ---- semantic helpers ----

    def is_paused(self) -> bool:
        return self.get(PAUSED) == "1"

    def pause(self) -> None:
        self.set(PAUSED, "1")

    def resume(self) -> None:
        self.set(PAUSED, None)

    def is_shutdown_requested(self) -> bool:
        return self.get(SHUTDOWN) == "1"

    def request_shutdown(self) -> None:
        self.set(SHUTDOWN, "1")

    def clear_shutdown(self) -> None:
        self.set(SHUTDOWN, None)
