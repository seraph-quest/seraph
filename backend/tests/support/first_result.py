"""Shared first-result setup: the GoalSnapshot workspace and onboarding progress payload.

Used by ``tests/test_first_result_setup.py`` and by tests that need a real GoalSnapshot task
(``tests/test_scheduler_dispatch_races_1025.py``). Request ``setup_workspace`` by importing it.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from config.settings import settings
from src.skills.manager import skill_manager
from src.workflows.manager import workflow_manager

_BACKEND = Path(__file__).parents[2]


@pytest.fixture
def setup_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    defaults = _BACKEND / "src/defaults/workflows/goal-snapshot-to-file.md"
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    shutil.copy(defaults, workflows)
    skills = tmp_path / "skills"
    skills.mkdir()
    shutil.copy(_BACKEND / "src/defaults/skills/goal-reflection.md", skills)
    skill_manager.init(str(tmp_path / "skills"))
    workflow_manager.init(str(workflows))
    yield tmp_path
    workflow_manager.init(str(tmp_path / "empty"))


def progress(**values):
    return {"starter": "local_snapshot", "step": "preview", "journey_id": "test-first-result", "title": "Read my first goal", "source": "", **values}
