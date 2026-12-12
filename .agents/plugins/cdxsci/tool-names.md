### Discovery ([discovery.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/discovery.py))
| Tool | Chars | What it does |
| :--- | :---: | :--- |
| `discover_search` | 15 | Search one provider or fan out, explicitly reporting unsupported constraints. |
| `discover_related` | 16 | Traverse citations, references, or semantic recommendations from one work. |
| `resolve_reference` | 17 | Resolve a DOI, arXiv identifier, title, or loose citation to ranked works. |
| `get_work` | 8 | Return one normalized work while preserving its provider identity (unversioned arXiv ID selects latest). |

### Metadata ([metadata.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/metadata.py))
| Tool | Chars | What it does |
| :--- | :---: | :--- |
| `prepare_source_deposit_metadata` | 31 | Build validated article metadata with exact decoded API evidence and fallback. | -> `prepare_deposit_metadata` 
| `prepare_article_metadata_by_doi` | 31 | Resolve a caller-selected DOI for one existing acquisition receipt. | -> `get_doi_from_receipt` 

### Acquisition & Local Import ([acquisition.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/acquisition.py))
| Tool | Chars | What it does |
| :--- | :---: | :--- |
| `plan_artifact_acquisition` | 25 | Resolve a URL-free acquisition summary without writing artifact bytes. |
| `acquire_artifact` | 16 | Acquire validated bytes into a catalog destination or staging and publish `acquisition.json`. |
| `get_acquisition_receipt` | 23 | Read and revalidate one acquisition receipt in a catalog destination or staging. |
| `list_local_import_inboxes` | 25 | List logical local-import inbox names without exposing host paths. |
| `import_local_artifact` | 21 | Validate one configured local PDF or gzip source and publish `acquisition.json`. |

### Materialization & End-to-End Procure ([materialization.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/materialization.py), [procure.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/procure.py))
| Tool | Chars | What it does |
| :--- | :---: | :--- |
| `materialize_source_deposit` | 26 | Validate one destination acquisition in place and publish `article.json` using one metadata strategy. | -> `materialize_
| `procure_source` | 14 | Acquire one source into a catalog destination and materialize `article.json` in the same leaf. | -> `procure_materialize_article`

### Catalogs & Inventory ([catalogs.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/catalogs.py))
| Tool | Chars | What it does |
| :--- | :---: | :--- |
| `list_article_catalogs` | 21 | List configured catalog names and any destinations opened this session. |
| `inspect_article_catalog` | 23 | Inspect direct-child `article.json` membership and whether `inventory.jsonl` is present. |
| `rebuild_article_inventory` | 25 | Rebuild `inventory.jsonl` from every current direct-child `article.json` sentinel. | -> `rebuild_primary_inventory_jsonl`
| `fold_article_inventory` | 22 | Fold direct-child `inventory.jsonl` stores into this catalog's `inventory.jsonl`. | -> `rebuild_secondary_inventory_jsonl`

### Providers ([providers.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/providers.py))
| Tool | Chars | What it does |
| :--- | :---: | :--- |
| `list_procurement_providers` | 26 | List non-exclusive artifact, authority, aggregator, and access roles. |




Analyzed metadata.py:L1-62
Analyzed acquisition.py:L1-108
Analyzed materialization.py:L1-43
Analyzed procure.py:L1-42
Analyzed catalogs.py:L1-91
Analyzed providers.py:L1-22

Here are the exact inputs and return types for all **18** tools (required params in **bold**, optional params with defaults):

### Discovery ([discovery.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/discovery.py))
| Tool | Inputs | Output |
| :--- | :--- | :--- |
| `discover_search` | **`query`**, `source="all"`, `filters=None`, `categories=None`, `date_from=None`, `date_to=None`, `resource_type=None`, `sort=None`, `start=0`, `max_results=25` | `SearchResponse` (ranked `WorkRecord`s + unsupported-constraint notes) |
| `discover_related` | **`identifier`**, `kind="citations"`, `source=None`, `max_results=25` | `RelatedResponse` (related `WorkRecord`s: citations / references / recommendations) |
| `resolve_reference` | **`reference`**, `source="openalex"` | `ResolveResponse` (ranked candidate `WorkRecord`s for a DOI/arXiv/title/citation) |
| `get_work` | **`identifier`**, `source="openalex"` | `WorkRecord` (single normalized remote bibliographic record) |

provider_query 
list_paper_references 





### Metadata ([metadata.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/metadata.py))
| Tool | Inputs | Output |
| :--- | :--- | :--- |
| `prepare_source_deposit_metadata` | **`deposit_slug`**, **`artifact_provider`**, **`identifier`**, `fallback_sources=None` | `DepositMetadataBundle` (validated article metadata + API evidence) |
| `prepare_article_metadata_by_doi` | **`acquisition_slug`**, **`doi`**, `fallback_sources=None`, `catalog=None` | `DepositMetadataBundle` (metadata resolved from caller-selected DOI for an existing receipt) |

### Acquisition & Local Import ([acquisition.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/acquisition.py))
| Tool | Inputs | Output |
| :--- | :--- | :--- |
| `plan_artifact_acquisition` | **`provider`**, **`identifier`**, `artifacts=["source"]` | `ArtifactPlanSummary` (URL-free plan summary; writes nothing) |
| `acquire_artifact` | **`provider`**, **`identifier`**, `artifacts=["source"]`, `catalog=None` | `AcquisitionResult` (downloads bytes + writes `acquisition.json`) |
| `get_acquisition_receipt` | **`deposit_slug`**, `catalog=None` | `AcquisitionManifest` (revalidated `acquisition.json` receipt) |
| `list_local_import_inboxes` | *(none)* | `LocalImportInboxCatalog` (logical inbox names without host paths) |
| `import_local_artifact` | **`inbox`**, **`leaf`**, **`deposit_slug`**, `catalog=None` | `AcquisitionResult` (validates local PDF/gzip + writes `acquisition.json`) |

get_artifacts
inspect_receipt


### Materialization & End-to-End Procure ([materialization.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/materialization.py), [procure.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/procure.py))
| Tool | Inputs | Output |
| :--- | :--- | :--- |
| `materialize_source_deposit` | **`catalog`**, **`acquisition_slug`**, `main_tex=None`, `metadata=ArtifactIdentityMetadata()`, `rebuild=False` | `SourceMaterializationResult` (validates acquired leaf + publishes `article.json`) |
| `procure_source` | **`provider`**, **`identifier`**, **`catalog`**, `artifacts=["source","pdf","html"]`, `main_tex=None`, `metadata=ArtifactIdentityMetadata()` | `ProcureResult` (lock-step acquire + materialize `article.json` in one call) |


download_article

### Catalogs & Inventory ([catalogs.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/catalogs.py))
| Tool | Inputs | Output |
| :--- | :--- | :--- |
| `list_article_catalogs` | *(none)* | `ArticleCatalogListResponse` (`catalogs`: list of `{name}`) |
| `inspect_article_catalog` | **`catalog`** | `ArticleCatalogSnapshotResponse` (`name`, `article_count`, `slugs`, `has_inventory`) |
| `rebuild_article_inventory` | **`catalog`**, `force=False` | `ArticleInventoryResultResponse` (`catalog`, `article_count`, `slugs`) |
| `fold_article_inventory` | **`catalog`**, `force=False` | `ArticleInventoryResultResponse` (`catalog`, `article_count`, `slugs`) |

list_catalogs 
inspect_catalog 
build_leaf_inventory
build_parent_inventory

### Providers ([providers.py](file:///D:/aghado01/codex-scientiae/src/mcp-servers/procurement_mcp/tools/providers.py))
| Tool | Inputs | Output |
| :--- | :--- | :--- |
| `list_procurement_providers` | *(none)* | `ProviderCatalogResponse` (`providers`: roles/capabilities per provider) |

list_providers 