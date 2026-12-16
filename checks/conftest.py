"""Shared fixtures. Paths come from environment variables so the same checks
run against any rendered snapshot:

    CVP_INTENT    intent file the snapshot was rendered from (default intent/lab.yml)
    CVP_BUILD     build folder from playbooks/render.yml (default build)
    BATFISH_HOST  Batfish service to use (default localhost)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cvp import intent as cvp_intent  # noqa: E402


@pytest.fixture(scope="session")
def intent_path() -> Path:
    return Path(os.environ.get("CVP_INTENT", ROOT / "intent" / "lab.yml"))


@pytest.fixture(scope="session")
def intent(intent_path):
    return cvp_intent.load(intent_path)


@pytest.fixture(scope="session")
def build_dir() -> Path:
    return Path(os.environ.get("CVP_BUILD", ROOT / "build"))
