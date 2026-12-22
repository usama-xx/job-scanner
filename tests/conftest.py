"""Pytest bootstrap: make the matcher package root importable.

The suite runs from the work-dir root; ``core`` lives there, not under
``tests/``. This inserts the package root (the parent of ``tests/``) at
the front of ``sys.path`` so ``from core.matcher import ...`` works
regardless of the invoking working directory.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
