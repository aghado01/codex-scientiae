"""Inspection and recursive inventory operations over named shelves (catalogs)."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass

from jsonl_engine.inventory_catalog import (
    InventoryCatalogResult,
    InventoryOwnership,
    build_inventory,
    build_inventory_tree,
    discover_article_paths,
    fold_inventory,
    inspect_inventory_ownership,
)
from procurement.storage.catalogs import ArticleCatalogDescriptor, ArticleCatalogRoots
from procurement.storage.safety import is_link_or_reparse


@dataclass(frozen=True)
class ArticleCatalogSnapshot:
    """Direct-child membership observed without publishing an inventory."""

    name: str
    catalog_dir: str
    article_count: int
    slugs: tuple[str, ...]
    has_inventory: bool
    inventory_ownership: InventoryOwnership = "absent"
    child_inventories: tuple[str, ...] = ()
    foreign_inventories: tuple[str, ...] = ()
    flat_pdf_count: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "catalog_dir": self.catalog_dir,
            "article_count": self.article_count,
            "slugs": list(self.slugs),
            "has_inventory": self.has_inventory,
            "inventory_ownership": self.inventory_ownership,
            "child_inventories": list(self.child_inventories),
            "foreign_inventories": list(self.foreign_inventories),
            "flat_pdf_count": self.flat_pdf_count,
        }


class ArticleCatalogService:
    """Delegate named shelf inventory operations to jsonl_engine."""

    def __init__(self, catalog_roots: ArticleCatalogRoots) -> None:
        self._catalog_roots = catalog_roots

    def catalogs(self) -> tuple[ArticleCatalogDescriptor, ...]:
        """Return the configured shelf (catalog) descriptors."""

        return self._catalog_roots.catalogs()

    def resolve(self, name: str) -> ArticleCatalogDescriptor:
        """Resolve one configured shelf name or workspace-relative shelf path."""

        return self._catalog_roots.resolve(name)

    def inspect(self, name: str) -> ArticleCatalogSnapshot:
        """Validate path topology and report direct-child leaves, sub-inventories, and flat PDFs."""
        descriptor = self.resolve(name)
        article_paths = discover_article_paths(
            descriptor.catalog_dir,
            publication_root=descriptor.publication_root,
        )
        slugs = tuple(os.path.basename(os.path.dirname(path)) for path in article_paths)
        inventory_path = os.path.join(descriptor.catalog_dir, "inventory.jsonl")
        ownership = inspect_inventory_ownership(inventory_path)
        child_inventories: list[str] = []
        foreign_inventories: list[str] = []
        flat_pdf_count = 0
        try:
            names = sorted(descriptor.publication_root.list_names(), key=str.casefold)
        except OSError:
            names = []
        for entry in names:
            try:
                info = descriptor.publication_root.stat_child(entry)
            except OSError:
                continue
            if is_link_or_reparse(info):
                continue
            if stat.S_ISREG(info.st_mode) and entry.casefold().endswith(".pdf"):
                flat_pdf_count += 1
            elif stat.S_ISDIR(info.st_mode):
                child_inv = os.path.join(descriptor.catalog_dir, entry, "inventory.jsonl")
                child_own = inspect_inventory_ownership(child_inv)
                if child_own == "inventory":
                    child_inventories.append(entry)
                elif child_own == "foreign":
                    foreign_inventories.append(entry)
        return ArticleCatalogSnapshot(
            name=descriptor.name,
            catalog_dir=descriptor.catalog_dir,
            article_count=len(slugs),
            slugs=slugs,
            has_inventory=_catalog_has_inventory(descriptor),
            inventory_ownership=ownership,
            child_inventories=tuple(child_inventories),
            foreign_inventories=tuple(foreign_inventories),
            flat_pdf_count=flat_pdf_count,
        )

    def status(self, name: str) -> ArticleCatalogSnapshot:
        """Return shelf status snapshot (canonical alias for inspect)."""
        return self.inspect(name)

    def build(
        self,
        name: str,
        *,
        recursive: bool = False,
        force: bool = False,
    ) -> InventoryCatalogResult:
        """Build ``inventory.jsonl`` bottom-up from leaves and/or owned child inventories."""
        descriptor = self.resolve(name)
        return build_inventory_tree(
            catalog_dir=descriptor.catalog_dir,
            recursive=recursive,
            force=force,
            publication_root=descriptor.publication_root,
        )

    def rebuild(self, name: str, *, force: bool = False) -> InventoryCatalogResult:
        """Publish the named shelf inventory from safe direct-child article.json discovery."""
        descriptor = self.resolve(name)
        return build_inventory(
            catalog_dir=descriptor.catalog_dir,
            force=force,
            publication_root=descriptor.publication_root,
        )

    def fold(self, name: str, *, force: bool = False) -> InventoryCatalogResult:
        """Publish the named shelf inventory from direct-child owned inventory.jsonl stores."""
        descriptor = self.resolve(name)
        return fold_inventory(
            catalog_dir=descriptor.catalog_dir,
            force=force,
            publication_root=descriptor.publication_root,
        )


def _catalog_has_inventory(descriptor: ArticleCatalogDescriptor) -> bool:
    try:
        info = descriptor.publication_root.stat_leaf("inventory.jsonl")
    except FileNotFoundError:
        return False
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and not is_link_or_reparse(info)


__all__ = ["ArticleCatalogService", "ArticleCatalogSnapshot"]
