"""Application settings and PII-free candidate profile validation."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

FORBIDDEN_PII_KEYS: frozenset[str] = frozenset(
    {
        "name",
        "full_name",
        "email",
        "e_mail",
        "phone",
        "mobile",
        "telephone",
        "address",
        "street",
        "hkid",
        "passport",
        "dob",
    }
)

_EMAIL_VALUE_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_api_key: str = Field(min_length=8)
    gemini_api_key: str = Field(min_length=1)
    gemini_model: str = "gemini-2.5-flash"
    extension_id: str = ""
    llm_max_rpm: int = Field(default=12, ge=1)
    max_daily_evals: int = Field(default=100, ge=1)
    max_daily_packs: int = Field(default=20, ge=1)
    sqlite_path: Path = Path("/app/data/jobs.db")
    cv_blob_dir: Path = Path("/app/data/cv_blobs")
    backup_dir: Path = Path("/app/data/backups")
    profile_path: Path = Path("/app/config/base_profile.yaml")

    # Job-alert emails (read-only IMAP). Leave IMAP_USER empty to turn this off.
    imap_host: str = "imap.gmail.com"
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_user: str = ""
    imap_password: SecretStr = SecretStr("")
    imap_folder: str = "INBOX"
    alert_sender_domains: str = "jobsdb.com,linkedin.com,indeed.com,seek.com"
    email_poll_minutes: int = Field(default=60, ge=0)
    email_lookback_days: int = Field(default=14, ge=1, le=90)

    @property
    def email_configured(self) -> bool:
        return bool(self.imap_user.strip() and self.imap_password.get_secret_value())

    @property
    def sender_domains(self) -> tuple[str, ...]:
        return tuple(
            d.strip().lower().lstrip("@") for d in self.alert_sender_domains.split(",") if d.strip()
        )


class ProjectSummary(BaseModel):
    """Single project entry inside the candidate profile."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    stack: list[str] = Field(default_factory=list)


def _scan_for_pii(node: Any, path: str = "") -> None:
    """Reject forbidden PII keys or email literals anywhere in the profile tree."""
    if isinstance(node, dict):
        for key, value in node.items():
            key_str = str(key).strip().lower()
            current_path = f"{path}.{key_str}" if path else key_str
            if key_str in FORBIDDEN_PII_KEYS:
                raise ValueError(f"Forbidden PII field '{current_path}' in base_profile.yaml")
            _scan_for_pii(value, current_path)
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _scan_for_pii(item, f"{path}[{idx}]")
    elif isinstance(node, str) and _EMAIL_VALUE_RE.search(node):
        raise ValueError(f"Email literal detected in base_profile.yaml at '{path}'")


class BaseProfile(BaseModel):
    """Validated, PII-free candidate skill profile sent to LLM evaluation."""

    model_config = ConfigDict(extra="forbid")

    target_roles: list[str] = Field(min_length=1)
    years_experience: float = Field(ge=0.0, le=50.0)
    languages: list[str] = Field(default_factory=list)
    skills: list[str] = Field(min_length=1)
    skill_aliases: dict[str, str] = Field(default_factory=dict)
    projects: list[ProjectSummary] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def reject_pii_fields(cls, data: Any) -> Any:
        """Fail startup if any contact or identity PII appears in the profile."""
        _scan_for_pii(data)
        return data


class LoadedProfile(BaseModel):
    """Loaded profile paired with its SHA-256 hash and normalized skill lookups."""

    profile: BaseProfile
    sha256: str
    canonical_skills_lower: dict[str, str]
    alias_map_lower: dict[str, str]


def load_base_profile(path: Path) -> LoadedProfile:
    """Load, hash, and validate base_profile.yaml from disk."""
    raw_bytes = path.read_bytes()
    profile_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    parsed = yaml.safe_load(raw_bytes)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected YAML mapping in {path}")

    profile = BaseProfile.model_validate(parsed)
    canonical_skills_lower = {skill.strip().lower(): skill.strip() for skill in profile.skills}
    alias_map_lower: dict[str, str] = {}
    for alias, canonical in profile.skill_aliases.items():
        canonical_clean = canonical.strip()
        if canonical_clean.lower() in canonical_skills_lower:
            alias_map_lower[alias.strip().lower()] = canonical_skills_lower[canonical_clean.lower()]
        else:
            alias_map_lower[alias.strip().lower()] = canonical_clean

    return LoadedProfile(
        profile=profile,
        sha256=profile_sha256,
        canonical_skills_lower=canonical_skills_lower,
        alias_map_lower=alias_map_lower,
    )
