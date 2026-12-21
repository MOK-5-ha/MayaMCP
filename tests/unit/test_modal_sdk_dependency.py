"""Guardrails for the Modal SDK used by ``deploy.py`` at deploy time.

The SDK is a deploy-time tool, not a runtime dependency of the served ASGI app,
so its constraint lives in the ``deploy`` extra of ``pyproject.toml`` rather
than in ``requirements.txt`` (which is baked into the Modal container image).
"""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement

REPO_ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = REPO_ROOT / "pyproject.toml"
REQUIREMENTS = REPO_ROOT / "requirements.txt"


def _deploy_requirements() -> list[str]:
    with PYPROJECT.open("rb") as fh:
        data = tomllib.load(fh)
    return data["project"]["optional-dependencies"]["deploy"]


def _modal_requirement() -> Requirement:
    requirements = [Requirement(raw) for raw in _deploy_requirements()]
    matches = [req for req in requirements if req.name.lower() == "modal"]
    assert len(matches) == 1, "Modal SDK must be declared exactly once in the deploy extra"
    return matches[0]


def test_modal_sdk_is_tracked_as_a_deploy_dependency():
    """A missing declaration reproduces the untracked, deprecated SDK."""
    req = _modal_requirement()
    assert req.specifier, "Modal SDK needs an explicit version constraint"


def test_modal_sdk_constraint_excludes_deprecated_releases():
    req = _modal_requirement()
    spec = req.specifier
    # Modal deprecated SDK releases older than the minimum supported series.
    assert not spec.contains("1.1.4")
    assert spec.contains("1.2.0")
    # Stay inside the validated major series.
    assert spec.contains("1.7.0")
    assert not spec.contains("2.0.0")


def test_modal_sdk_is_not_baked_into_the_container_image():
    requirements = REQUIREMENTS.read_text(encoding="utf-8")
    pinned = [
        line
        for line in requirements.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not [line for line in pinned if Requirement(line).name.lower() == "modal"]
