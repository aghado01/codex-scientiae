---
name: batch-procure
description: >
  Run a consolidated sequential batch procurement of multiple scholarly papers into one
  Codex Scientiae catalog destination using the procurement MCP background job tools
  (start_batch_procure, get_batch_procure_status, cancel_batch_procure). Use when the user
  provides a list of arXiv/Zenodo papers to procure into one folder under supellex-private/ or
  runs /batch-procure.
---

Use the connected procurement MCP (`procurement_tools` in Antigravity, `scientiae-procurement`
in other clients). Load its `batch_procurement` prompt and follow that document. Do not read
`src/procurement` and do not shell out to `python -m procurement.cli`.

1. Call `start_batch_procure` with `catalog` (`inventory` or `supellex-private/<collection>/<topic>`),
   `identifiers`, and optional `provider`/`artifacts`. It validates the destination, skips
   already-materialized leaves, resolves unversioned arXiv IDs, and runs sequentially against
   the shared `rate-clock.json`.
2. Poll `get_batch_procure_status(batch_id=..., wait_seconds=20)` until `state` is no longer
   `"running"`. Use `cancel_batch_procure(batch_id=...)` to stop cooperatively if requested.
3. On terminal state (`completed`, `halted_by_rate_limit`, or `cancelled`), report counts and
   `remaining`, then disposition every non-clean row in `items`:
   - **Triage** (leave as-is and report),
   - **Manual repair** (`materialize_source_deposit` without re-downloading), or
   - **Rubber stamp** (accept an HTML witness gap on a source-ready leaf).
4. If any manual repair wrote or replaced `article.json`, call
   `rebuild_article_inventory(catalog=..., force=true)` once.
