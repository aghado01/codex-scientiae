"""Sequential batch procurement contracts."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator, model_validator

from procurement.domain.acquisition.planning import ArtifactKind, _unique_text
from procurement.domain.base import DomainModel
from procurement.domain.deposits import validate_catalog_destination

BatchJobState = Literal[
    "running",
    "completed",
    "halted_by_rate_limit",
    "cancelled",
    "failed",
]
BatchItemStatus = Literal[
    "deposited",
    "skipped",
    "failed",
    "rate_limited",
]


class BatchProcureRequest(DomainModel):
    """One sequential multi-identifier procure request against a catalog destination."""

    catalog: str = Field(min_length=1)
    identifiers: tuple[str, ...] = Field(min_length=1)
    provider: str = Field(default="arxiv", min_length=1)
    artifacts: tuple[ArtifactKind, ...] = Field(
        default=("source", "pdf", "html"),
        min_length=1,
        json_schema_extra={"uniqueItems": True},
    )
    rebuild_inventory: bool = True
    continue_on_rate_limit: bool = False

    @field_validator("provider", mode="before")
    @classmethod
    def _strip_provider(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("provider must be a non-empty string")
        return value.strip()

    @field_validator("catalog", mode="before")
    @classmethod
    def _catalog_destination(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("catalog destination must be a non-empty string")
        return validate_catalog_destination(value)

    @field_validator("identifiers", mode="before")
    @classmethod
    def _strip_identifiers(cls, value: object) -> tuple[str, ...]:
        if isinstance(value, (str, bytes)) or not hasattr(value, "__iter__"):
            raise ValueError("identifiers must be a non-empty sequence of strings")
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("every identifier must be a non-empty string")
            cleaned.append(item.strip())
        if not cleaned:
            raise ValueError("identifiers must contain at least one identifier")
        return tuple(cleaned)

    @field_validator("artifacts", mode="before")
    @classmethod
    def _deduplicate_artifacts(cls, value: object) -> tuple[str, ...]:
        return _unique_text(value, label="artifacts")

    @model_validator(mode="after")
    def _require_source_artifact(self) -> "BatchProcureRequest":
        if "source" not in self.artifacts:
            raise ValueError("batch procure requires 'source' in artifacts")
        return self


class BatchArtifactOutcome(DomainModel):
    """Compact per-form acquisition outcome recorded on a deposited batch item."""

    kind: ArtifactKind
    status: str
    error: str | None = None


class BatchItemRecord(DomainModel):
    """Per-identifier outcome recorded during sequential batch procurement."""

    identifier: str
    slug: str | None = None
    status: BatchItemStatus
    reason: str | None = None
    error: str | None = None
    forms: tuple[ArtifactKind, ...] = ()
    outcomes: tuple[BatchArtifactOutcome, ...] = ()


class BatchJobStatus(DomainModel):
    """Point-in-time snapshot of one sequential batch procurement job."""

    batch_id: str
    state: BatchJobState
    catalog: str
    provider: str
    total: int = Field(ge=0)
    deposited: int = Field(ge=0)
    skipped: int = Field(ge=0)
    failed: int = Field(ge=0)
    halted_by_rate_limit: bool
    cancelled: bool
    current_identifier: str | None = None
    remaining: tuple[str, ...] = ()
    items: tuple[BatchItemRecord, ...] = ()
    inventory_rebuilt: bool = False
    inventory_article_count: int | None = None
    error: str | None = None


__all__ = [
    "BatchArtifactOutcome",
    "BatchItemRecord",
    "BatchItemStatus",
    "BatchJobState",
    "BatchJobStatus",
    "BatchProcureRequest",
]
