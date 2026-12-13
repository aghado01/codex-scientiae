"""Durable content-addressed bibliographic curation registry."""

from ..ordering import KeyComparison
from .catalog import KindCatalog
from .registry import Registry


@KindCatalog.register
class CurationRegistry(Registry):
    """Durable bibliographic metadata keyed by artifact content SHA-256."""

    KIND = "curation"
    VERSION = "0.1"
    RECORD_SCHEMA = "curation.schema.json"
    NAME_FORMAT = "curation.jsonl"
    KEY_COMPARISON = KeyComparison.ORDINAL_IGNORE_CASE
