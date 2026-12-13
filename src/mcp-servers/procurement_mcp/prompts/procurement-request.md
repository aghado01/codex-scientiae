# Atomic Procurement & Shelf Workflows

Compose the atomic `article_*` and `inventory_*` tools cleanly by scope:

## 1. Remote Paper → Shelf Leaf
1. `article_fetch(id, provider="arxiv", shelf="<shelf>", latex=True, pdf=True, html=True)` (pass `dry_run=True` to preview without writing).
2. `article_enrich(shelf="<shelf>", slug="<slug>")` (or pass confirmed `doi="10.xxxx/..."` or `curated={...}`).
3. `article_materialize(shelf="<shelf>", slug="<slug>")` (100% offline/local; pass `force=True` to refresh an existing `article.json` after enrichment or new forms).
4. `inventory_build(shelf="<shelf>", force=True)` (or `recursive=True` on a parent shelf like `gauntlet` or `supellex`).

## 2. Local Inbox File → Shelf Leaf
1. `article_stage(inbox="manual", file="<filename>", shelf="<shelf>", slug="<slug>", cleanup=True)` (validates & copies bytes, writes `acquisition.json`, deletes inbox copy only after SHA-256 verification).
2. `article_inspect(shelf="<shelf>", slug="<slug>")` (strictly read-only: inspect `first_page_lines`, `candidate_dois`, `candidate_isbns`; never treat uncorroborated PDF candidates as canonical IDs without checking).
3. Use `query_identify` / `query_search` if needed to confirm a DOI, then `article_enrich(shelf="<shelf>", slug="<slug>", doi="<confirmed-doi>")` or `curated={...}` for monographs/notes not in OpenAlex.
4. `article_materialize(shelf="<shelf>", slug="<slug>", force=True)`.

## 3. Flat Downloaded PDFs (`pdfs/<topic>/`)
1. `inventory_scan(shelf="<shelf>", recursive=False, offset=0, limit=50)` (incremental by SHA-256; skips foreign/chapter-split inventories; returns paginated unresolved summaries).
2. For unresolved PDFs, inspect front matter on demand, confirm DOI via `query_identify` or extract curated fields, then call `inventory_enrich(shelf="<shelf>", slug="<slug>", doi=...)` or `curated={...}` (persists durably in `curation.jsonl` keyed by SHA-256 and refreshes `inventory.jsonl`).
3. `inventory_build(shelf="pdfs", recursive=True, force=True)` to roll up child shelves.
