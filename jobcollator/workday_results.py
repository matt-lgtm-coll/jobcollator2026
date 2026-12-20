"""The Workday results file shared by workday_home.py (writes it, on the
home computer) and collect.py (reads it, on GitHub)."""
import json
from pathlib import Path


def load_results(path: Path) -> dict:
    if not path.exists():
        return {"companies": {}}
    with open(path, encoding="utf-8") as f:
        return json.load(f)
