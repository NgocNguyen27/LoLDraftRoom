"""Paths shared by the local app and analysis commands."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".draft-room"
GRID_DB = RUNTIME / "grid.sqlite3"
