"""Deliverables: frozen copies of task artifacts.

When a task closes `done` with `artifacts=...`, the named workspace files
are copied into `data/deliverables/<task_id>/` and recorded in the
`artifacts` table. Workspace files keep changing as agents work; the
deliverable is the snapshot at closure. The dashboard's Work board /
Deliverables views and `ai-organism deliverables` read from here.
"""
from __future__ import annotations

import mimetypes
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from ..db import connect

# The stdlib table (especially on Windows, which consults the registry)
# misses several types agents ship constantly; without these, a .md plan
# would render as "binary — download only" in the dashboard.
for _ext, _ct in {
    ".md": "text/markdown", ".markdown": "text/markdown",
    ".yaml": "application/yaml", ".yml": "application/yaml",
    ".toml": "application/toml", ".log": "text/plain",
    ".csv": "text/csv", ".py": "text/x-python",
}.items():
    mimetypes.add_type(_ct, _ext)

# Types the dashboard renders inline (everything else is download-only).
_TEXTUAL_TYPES = {
    "application/json", "application/xml", "application/x-yaml",
    "application/yaml", "application/javascript", "application/toml",
    "application/x-sh", "application/sql",
}


def is_textual(content_type: str | None) -> bool:
    ct = (content_type or "").split(";")[0].strip().lower()
    return ct.startswith("text/") or ct in _TEXTUAL_TYPES


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class ArtifactRecord:
    id: int
    task_id: str
    agent_id: str | None
    name: str            # workspace-relative name, posix separators
    stored_path: str     # relative to the deliverables dir
    size_bytes: int
    content_type: str | None
    created_ts: str


def _from_row(row: Any) -> ArtifactRecord:
    return ArtifactRecord(
        id=row["id"], task_id=row["task_id"], agent_id=row["agent_id"],
        name=row["name"], stored_path=row["stored_path"],
        size_bytes=row["size_bytes"], content_type=row["content_type"],
        created_ts=row["created_ts"],
    )


class ArtifactStore:
    def __init__(self, db_path: Path, deliverables_dir: Path) -> None:
        self.db_path = db_path
        self.deliverables_dir = deliverables_dir

    def attach(
        self,
        *,
        task_id: str,
        agent_id: str | None,
        src: Path,
        rel_name: str,
    ) -> ArtifactRecord:
        """Freeze `src` as a deliverable of `task_id`.

        `rel_name` must be the already-sandbox-validated workspace-relative
        path of `src` (no `..`, not absolute) — callers resolve through
        `resolve_in_workspace` first and pass `src.relative_to(workspace)`.
        Re-attaching the same name for the same task overwrites the copy
        and the row (idempotent for retried closes).
        """
        name = PurePosixPath(rel_name.replace("\\", "/"))
        if name.is_absolute() or ".." in name.parts or not name.parts:
            raise ValueError(f"invalid artifact name: {rel_name!r}")
        dest = self.deliverables_dir / task_id / Path(*name.parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        size = dest.stat().st_size
        ctype = mimetypes.guess_type(name.name)[0]
        stored = (Path(task_id) / Path(*name.parts)).as_posix()
        with connect(self.db_path) as c:
            c.execute(
                "DELETE FROM artifacts WHERE task_id=? AND name=?",
                (task_id, str(name)),
            )
            cur = c.execute(
                "INSERT INTO artifacts (task_id, agent_id, name, stored_path, "
                "size_bytes, content_type, created_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, agent_id, str(name), stored, size, ctype, _now()),
            )
            row_id = cur.lastrowid
        rec = self.get(int(row_id))
        assert rec is not None
        return rec

    def get(self, artifact_id: int) -> ArtifactRecord | None:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT * FROM artifacts WHERE id=?", (artifact_id,)
            ).fetchone()
        return _from_row(row) if row else None

    def list(self, *, task_id: str | None = None, limit: int = 200) -> list[ArtifactRecord]:
        with connect(self.db_path) as c:
            if task_id is not None:
                rows = c.execute(
                    "SELECT * FROM artifacts WHERE task_id=? "
                    "ORDER BY created_ts DESC, id DESC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM artifacts ORDER BY created_ts DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [_from_row(r) for r in rows]

    def file_path(self, rec: ArtifactRecord) -> Path:
        """Absolute path of the frozen copy, containment-checked.

        stored_path comes from our own DB, but the check keeps a tampered
        row from ever serving a file outside the deliverables tree.
        """
        base = self.deliverables_dir.resolve()
        p = (base / rec.stored_path).resolve()
        if not p.is_relative_to(base):
            raise ValueError(f"artifact {rec.id} stored_path escapes the deliverables dir")
        return p
