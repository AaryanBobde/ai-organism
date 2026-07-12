"""Enable `python -m ai-organism` as an alias for the `ai-organism` console script.

Handy when the install's Scripts directory isn't on PATH (common on Windows).
"""
from .cli import app

if __name__ == "__main__":
    app()
