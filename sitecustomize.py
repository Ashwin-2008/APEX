"""Make the repository-root development command import the backend package.

Python loads sitecustomize automatically from the current environment. Keeping
this tiny path bootstrap at the repository root means both
`python -m uvicorn app.main:app` and the documented PYTHONPATH form work.
"""
from pathlib import Path
import sys

backend = str(Path(__file__).resolve().parent / "backend")
if backend not in sys.path:
    sys.path.insert(0, backend)
