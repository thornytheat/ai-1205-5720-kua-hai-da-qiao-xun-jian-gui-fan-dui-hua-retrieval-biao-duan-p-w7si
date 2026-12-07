"""Pytest bootstrap: make the src/ layout importable without an editable install.

The project documents ``PYTHONPATH=src python3 -m unittest ...``; this conftest lets a
plain ``pytest`` invocation from the repository root resolve ``bridge_inspect_rag`` too.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
