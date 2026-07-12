"""Founder web dashboard (FastAPI + Jinja2 + HTMX).

No node toolchain. HTMX is loaded from a CDN <script> tag in the base layout;
all live updates are HTML fragments returned by partial endpoints. State is
read straight from the SQLite DB on every request — the dashboard owns no
mutable state of its own beyond tiny POST handlers (pause/resume/shutdown).
"""
from .app import app, build_app  # noqa: F401
