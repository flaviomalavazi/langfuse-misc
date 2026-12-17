import shutil
from pathlib import Path

import pytest

from .fake_langfuse import FakeLangfuse

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def repo(tmp_path):
    """A throwaway copy of the shipped catalog, settings and project files."""
    shutil.copytree(REPO / "catalog", tmp_path / "catalog")
    shutil.copytree(REPO / "projects", tmp_path / "projects")
    shutil.copy(REPO / "settings.yaml", tmp_path / "settings.yaml")
    return tmp_path


@pytest.fixture
def fakes():
    return {}


@pytest.fixture
def factory(fakes):
    def make(cat, project):
        return fakes.setdefault(project.name, FakeLangfuse())
    return make
