"""The inventory registry: one shelf-addressed row per article or flat artifact under a shelf root.

Each row extends ``article.schema.json`` with a shelf-relative ``address`` (declared as
``x-identity: ["/address"]`` in ``inventory-entry.schema.json``), and stores ``source_forms[].path``
and ``evidence.provider_metadata[].path`` relative to the owning ``inventory.jsonl`` directory.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Mapping

from ..ordering import KeyComparison
from .catalog import KindCatalog
from .registry import Registry

INVENTORY_ENTRY_SCHEMA_ID = "codex-scientiae/inventory-entry/0.1"


def _prefix_relative(path: str, prefix: str) -> str:
    cleaned = path.replace("\\", "/")
    return f"{prefix}/{cleaned}"


def project_article_to_inventory_entry(
    article: Mapping[str, Any],
    *,
    address: str,
    prefix: str | None = None,
) -> Dict[str, Any]:
    """Project one leaf-relative article manifest into a shelf-addressed inventory entry."""
    entry = copy.deepcopy(dict(article))
    entry["schema"] = INVENTORY_ENTRY_SCHEMA_ID
    entry["address"] = address
    if prefix:
        for form in entry.get("source_forms") or []:
            if not isinstance(form, dict):
                continue
            if isinstance(form.get("path"), str):
                form["path"] = _prefix_relative(form["path"], prefix)
            if isinstance(form.get("derived_from"), str):
                form["derived_from"] = _prefix_relative(form["derived_from"], prefix)
        evidence = entry.get("evidence")
        if isinstance(evidence, dict):
            for item in evidence.get("provider_metadata") or []:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    item["path"] = _prefix_relative(item["path"], prefix)
    return entry


def relocate_inventory_entry(
    record: Mapping[str, Any],
    *,
    child: str,
) -> Dict[str, Any]:
    """Compose one child inventory entry upward by one directory hop."""
    relocated = copy.deepcopy(dict(record))
    relocated["schema"] = INVENTORY_ENTRY_SCHEMA_ID
    address = relocated.get("address")
    if isinstance(address, str) and address:
        relocated["address"] = _prefix_relative(address, child)
        path_prefix = child
    else:
        # Backward compatibility for owned v0.1 inventories whose rows lacked /address.
        slug = relocated.get("slug")
        if not isinstance(slug, str) or not slug:
            raise ValueError(f"child inventory '{child}' contains a row without address or slug")
        relocated["address"] = _prefix_relative(slug, child)
        path_prefix = None

    for form in relocated.get("source_forms") or []:
        if not isinstance(form, dict):
            continue
        if isinstance(form.get("path"), str):
            raw_path = form["path"].replace("\\", "/")
            if path_prefix is not None:
                form["path"] = _prefix_relative(raw_path, path_prefix)
            else:
                form["path"] = (
                    f"{child}/{raw_path}"
                    if "/" in raw_path
                    else f"{child}/{relocated['slug']}/{raw_path}"
                )
        if isinstance(form.get("derived_from"), str):
            raw_derived = form["derived_from"].replace("\\", "/")
            if path_prefix is not None:
                form["derived_from"] = _prefix_relative(raw_derived, path_prefix)
            else:
                form["derived_from"] = (
                    f"{child}/{raw_derived}"
                    if "/" in raw_derived
                    else f"{child}/{relocated['slug']}/{raw_derived}"
                )
    evidence = relocated.get("evidence")
    if isinstance(evidence, dict):
        for item in evidence.get("provider_metadata") or []:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                raw_meta = item["path"].replace("\\", "/")
                if path_prefix is not None:
                    item["path"] = _prefix_relative(raw_meta, path_prefix)
                else:
                    item["path"] = (
                        f"{child}/{raw_meta}"
                        if "/" in raw_meta
                        else f"{child}/{relocated['slug']}/{raw_meta}"
                    )
    return relocated


@KindCatalog.register
class InventoryRegistry(Registry):
    KIND = "inventory"
    VERSION = "0.2"
    RECORD_SCHEMA = "inventory-entry.schema.json"
    NAME_FORMAT = "inventory.jsonl"
    KEY_COMPARISON = KeyComparison.ORDINAL_IGNORE_CASE


__all__ = [
    "INVENTORY_ENTRY_SCHEMA_ID",
    "InventoryRegistry",
    "project_article_to_inventory_entry",
    "relocate_inventory_entry",
]
