"""Point the package at a throwaway copy of the repo so tests never touch real data/."""
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"

_tmp = Path(tempfile.mkdtemp(prefix="mlblogs-test-"))
shutil.copytree(REPO / "config", _tmp / "config")
shutil.copytree(REPO / "site", _tmp / "site")
os.environ["MLBLOGS_ROOT"] = str(_tmp)
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ.pop("BUTTONDOWN_API_KEY", None)
os.environ.pop("GITHUB_STEP_SUMMARY", None)
sys.path.insert(0, str(REPO))


@pytest.fixture
def root():
    data = _tmp / "data"
    if data.exists():
        shutil.rmtree(data)
    (_tmp / "config" / "overrides.yaml").write_text("include: []\nexclude: []\n")
    yield _tmp


@pytest.fixture
def fixture_bytes():
    return lambda name: (FIXTURES / name).read_bytes()
