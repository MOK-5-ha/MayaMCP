"""Guardrails for the frontend build toolchain pinned in the lockfile."""

import json
from pathlib import Path

from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_JSON = REPO_ROOT / "frontend" / "package.json"
LOCKFILE = REPO_ROOT / "frontend" / "package-lock.json"

# GHSA-p4f5-76q4-ffq7 / CVE-2026-140097: network-exposed Vite dev-server RCE.
# The first patched release in the locked 8.3 series is 8.3.7.
MIN_SAFE_VITE = Version("8.3.7")


def _locked_vite_version() -> Version:
    lock = json.loads(LOCKFILE.read_text(encoding="utf-8"))
    return Version(lock["packages"]["node_modules/vite"]["version"])


def test_locked_vite_is_patched_against_dev_server_rce():
    assert _locked_vite_version() >= MIN_SAFE_VITE


def test_vite_floor_requires_the_patched_series():
    package = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    spec = package["devDependencies"]["vite"]
    assert spec.startswith("^")
    assert Version(spec[1:]) >= MIN_SAFE_VITE


def test_vite_is_not_a_runtime_dependency():
    package = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    assert "vite" not in package.get("dependencies", {})
