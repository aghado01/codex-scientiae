# Batch Procurement Procedure

For multi-paper remote runs that would otherwise exceed per-call RPC timeouts:

1. Confirm the destination `shelf` (via `procurement_info`) and ordered list of `identifiers`.
2. Call `batch_start(shelf="<shelf>", identifiers=[...], provider="arxiv", latex=True, pdf=True, html=True, build_inventory=False)`.
3. Poll `batch_status(batch_id="<id>", wait_seconds=20)` until `state` reaches `completed`, `halted-rate-limit`, `cancelled`, or `failed`. Use `batch_cancel(batch_id="<id>")` to stop cooperatively after the in-flight item settles.
4. When complete, run `inventory_build(shelf="<shelf>", force=True)` explicitly to refresh `inventory.jsonl` (and `recursive=True` on parent shelves as needed).
5. For any failed items, inspect with `article_inspect`, optionally enrich with `article_enrich`, and re-run `article_materialize(..., force=True)`.
