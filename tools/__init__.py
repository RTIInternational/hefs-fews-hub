"""Local release management tools; never part of the installed package or Hub image."""

import sys
from pathlib import Path

# The tools reuse the Hub's manifest rules directly from a repository checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
