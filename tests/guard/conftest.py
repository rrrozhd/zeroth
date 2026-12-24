"""Load the standalone guard source tree without installing it into the core project."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

GUARD_SOURCE = Path(__file__).parents[2] / "packaging" / "guard" / "src"
sys.path.insert(0, str(GUARD_SOURCE))

from tests.guard.support import MODES, Desk  # noqa: E402


@pytest.fixture(params=MODES)
def desk(request, tmp_path) -> Desk:
    """One agent setup, driven synchronously, asynchronously, and async with a sync tool."""
    return Desk(tmp_path, request.param)
