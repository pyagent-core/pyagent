"""Shared pytest setup for the swarm tests."""

import sys
from pathlib import Path

# Several modules import helpers from sibling test modules by name. The repo runs
# pytest with --import-mode=importlib, which does not put this directory on the path.
sys.path.insert(0, str(Path(__file__).parent))
