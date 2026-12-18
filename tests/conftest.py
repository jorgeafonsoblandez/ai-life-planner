import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_feed_spacing(monkeypatch):
    """Each test starts with no recent requests, so the per-host gap never sleeps between tests."""
    import planner

    monkeypatch.setattr(planner, "_last_request", {})
