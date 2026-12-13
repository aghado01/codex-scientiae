"""Artifact kinds the engine declares, and the machinery they are declared with."""

from .base import BASE_HEADER_SCHEMA, BaseStore, StoreWriter
from .catalog import KindCatalog
from .registry import DuplicateEntry, Registry
from .article import (
    MAX_ARTICLE_MANIFEST_BYTES,
    ArticleManifest,
    ArticleMetadataContribution,
    ArticleMetadataExtension,
)
from .curation import CurationRegistry
from .inventory import (
    INVENTORY_ENTRY_SCHEMA_ID,
    InventoryRegistry,
    project_article_to_inventory_entry,
    relocate_inventory_entry,
)
from .schema_registry import SchemaRegistry

__all__ = [
    "BASE_HEADER_SCHEMA",
    "BaseStore",
    "StoreWriter",
    "KindCatalog",
    "Registry",
    "DuplicateEntry",
    "ArticleManifest",
    "ArticleMetadataContribution",
    "ArticleMetadataExtension",
    "MAX_ARTICLE_MANIFEST_BYTES",
    "CurationRegistry",
    "INVENTORY_ENTRY_SCHEMA_ID",
    "InventoryRegistry",
    "project_article_to_inventory_entry",
    "relocate_inventory_entry",
    "SchemaRegistry",
]
