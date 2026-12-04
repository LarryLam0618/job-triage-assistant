"""Tests for Settings and PII-free base_profile.yaml validation."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from app.config import load_base_profile

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_example_profile_loads_and_normalizes_aliases() -> None:
    loaded = load_base_profile(REPO_ROOT / "config" / "base_profile.example.yaml")
    assert loaded.profile.years_experience == 1.5
    assert len(loaded.sha256) == 64
    assert loaded.canonical_skills_lower["python"] == "Python"
    assert loaded.alias_map_lower["py"] == "Python"
    assert loaded.alias_map_lower["k8s"] == "Kubernetes"


@pytest.mark.parametrize("pii_key", ["name", "email", "phone", "address", "hkid"])
def test_profile_rejects_forbidden_pii_keys(tmp_path: Path, pii_key: str) -> None:
    data = {
        "target_roles": ["Backend Engineer"],
        "years_experience": 1.0,
        "skills": ["Python"],
        pii_key: "sensitive-value",
    }
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(ValidationError, match="Forbidden PII field"):
        load_base_profile(profile_path)


def test_profile_rejects_embedded_email_literal(tmp_path: Path) -> None:
    data = {
        "target_roles": ["Backend Engineer"],
        "years_experience": 1.0,
        "skills": ["Python"],
        "projects": [
            {
                "id": "demo",
                "summary": "Contact me at candidate@example.com for details.",
                "stack": ["Python"],
            }
        ],
    }
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(ValidationError, match="Email literal detected"):
        load_base_profile(profile_path)


def test_profile_forbids_unknown_extra_keys(tmp_path: Path) -> None:
    data = {
        "target_roles": ["Backend Engineer"],
        "years_experience": 1.0,
        "skills": ["Python"],
        "unexpected_section": "not-allowed",
    }
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(ValidationError):
        load_base_profile(profile_path)
