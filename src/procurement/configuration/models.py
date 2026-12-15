"""Validated non-secret settings and environment-derived credentials."""

from __future__ import annotations

import os
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from procurement.domain.deposits import validate_deposit_slug


class ProviderHttpSettings(BaseModel):
    """HTTP endpoint and request policy for one provider."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str
    secondary_base_url: str | None = None
    artifact_base_url: str | None = None
    secondary_artifact_base_url: str | None = None
    min_interval_seconds: float = Field(ge=0)
    jitter_seconds: float = Field(default=0.0, ge=0)
    html_asset_min_interval_seconds: float | None = Field(default=None, ge=0)
    html_asset_jitter_seconds: float | None = Field(default=None, ge=0)
    timeout_seconds: float = Field(gt=0)
    max_attempts: int = Field(default=3, ge=1)
    retry_rate_limits: bool = Field(default=False)


class CatalogSettings(BaseModel):
    """One logical shelf (source catalog) beneath the application workspace."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    path: str = Field(min_length=1)

    @field_validator("name", mode="before")
    @classmethod
    def _portable_name(cls, value: object) -> str:
        return validate_deposit_slug(value)


ShelfSettings = CatalogSettings


class LocalInboxSettings(BaseModel):
    """One logical local-import inbox beneath the application workspace."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    path: str = Field(min_length=1)

    @field_validator("name", mode="before")
    @classmethod
    def _portable_name(cls, value: object) -> str:
        return validate_deposit_slug(value)


class ArtifactLimitSettings(BaseModel):
    """Byte and archive-expansion limits for artifact workflows."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_bytes: int = Field(default=4 * 1024 * 1024 * 1024, gt=0)
    pdf_bytes: int = Field(default=1024 * 1024 * 1024, gt=0)
    html_bytes: int = Field(default=128 * 1024 * 1024, gt=0)
    expanded_source_bytes: int = Field(default=4 * 1024 * 1024 * 1024, gt=0)
    archive_entries: int = Field(default=100_000, gt=0)


class AcquisitionSettings(BaseModel):
    """Configured storage names and bounded acquisition policy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    staging_root: str = Field(min_length=1)
    catalogs: tuple[CatalogSettings, ...]
    local_inboxes: tuple[LocalInboxSettings, ...] = ()
    rate_clock_path: str | None = None
    lock_timeout_seconds: float = Field(default=60.0, gt=0)
    limits: ArtifactLimitSettings

    @property
    def shelves(self) -> tuple[ShelfSettings, ...]:
        """Return configured shelves (canonical alias for catalogs)."""
        return self.catalogs

    @property
    def default_shelf(self) -> str:
        """Return the logical name of the default deposit shelf."""
        for shelf in self.catalogs:
            if shelf.path == self.staging_root:
                return shelf.name
        return self.catalogs[0].name

    @model_validator(mode="before")
    @classmethod
    def _accept_shelves_key(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        normalized = dict(value)
        if "default_shelf" in normalized:
            raw_default = normalized.pop("default_shelf")
            if not isinstance(raw_default, str) or not raw_default.strip():
                raise ValueError("default_shelf must be a non-empty relative path")
            cleaned_default = raw_default.strip().rstrip("/")
            if not cleaned_default or "\\" in cleaned_default:
                raise ValueError("default_shelf must be a forward-slash relative path")
            leaf_name = cleaned_default.rsplit("/", 1)[-1]
            if "staging_root" not in normalized:
                normalized["staging_root"] = cleaned_default
            if "shelves" not in normalized and "catalogs" not in normalized:
                normalized["catalogs"] = [{"name": leaf_name, "path": cleaned_default}]

        has_shelves = "shelves" in normalized
        has_catalogs = "catalogs" in normalized
        if not has_shelves:
            return normalized
        shelves = normalized.pop("shelves")
        if has_catalogs and normalized["catalogs"] != shelves:
            raise ValueError(
                "acquisition settings cannot specify both 'shelves' and 'catalogs' with different entries"
            )
        normalized["catalogs"] = shelves
        return normalized

    @model_validator(mode="after")
    def _unique_logical_names(self) -> Self:
        catalogs = [catalog.name.casefold() for catalog in self.catalogs]
        if not catalogs:
            raise ValueError("acquisition settings require at least one catalog")
        if len(catalogs) != len(set(catalogs)):
            raise ValueError("catalog names must be unique")
        inboxes = [inbox.name.casefold() for inbox in self.local_inboxes]
        if len(inboxes) != len(set(inboxes)):
            raise ValueError("local inbox names must be unique")
        return self


class DiscoverySettings(BaseModel):
    """Composition settings for the discovery application."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[2]
    default_sources: tuple[str, ...]
    metadata_fallback_sources: tuple[str, ...]
    providers: dict[str, ProviderHttpSettings]
    acquisition: AcquisitionSettings


class RuntimeSecrets(BaseModel):
    """Credentials and contact values read from the process environment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    contact_email: str | None = None
    openalex_api_key: SecretStr | None = Field(default=None, repr=False)
    semantic_scholar_api_key: SecretStr | None = Field(default=None, repr=False)

    @classmethod
    def from_environment(cls) -> "RuntimeSecrets":
        return cls(
            contact_email=os.environ.get("CDXSCI_SCHOLAR_MAILTO") or None,
            openalex_api_key=os.environ.get("OPENALEX_API_KEY") or None,
            semantic_scholar_api_key=os.environ.get("SEMANTIC_SCHOLAR_API_KEY") or None,
        )

    def user_agent(self, product: str = "codex-scientiae-procurement/0.1") -> str:
        if self.contact_email:
            return f"{product} (mailto:{self.contact_email})"
        return product
