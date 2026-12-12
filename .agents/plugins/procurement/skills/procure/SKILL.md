---
name: procure
description: >
  Procure a scholarly paper (or bytes-only / local import) into a Codex Scientiae destination
  with the procurement MCP (procurement_tools / scientiae-procurement). Use when the user asks
  to procure, acquire, ingest, fetch, or drop an arXiv/Zenodo paper, source tarball, PDF, or
  HTML paper into inventory or a workspace-relative folder under git-ignored supellex-private/.
  Use when the user runs /procure. For multi-paper lists, use /batch-procure instead.
---

Use the connected procurement MCP (`procurement_tools` in Antigravity, `scientiae-procurement`
in other clients). Load its `procurement_request` prompt and follow that document. Do not read
`src/procurement`.

- Single source-ready paper: resolve unversioned arXiv IDs with `get_work` (source `arxiv`),
  then call `procure_source` (`provider`, `identifier`, `catalog`). After any deposit, rebuild
  the first-order inventory with `rebuild_article_inventory(catalog=..., force=true)`.
- Bytes-only or local files: use `acquire_artifact` or `list_local_import_inboxes` +
  `import_local_artifact` (+ `materialize_source_deposit` when a source-ready leaf is needed).
- Multi-paper batches or figure-heavy HTML papers that risk client RPC timeouts: use
  `/batch-procure` (`start_batch_procure` → `get_batch_procure_status`).

The local corpus is git-ignored `supellex-private/`. Configured catalog `inventory` resolves to
`supellex-private/staging`. A workspace-relative catalog is `supellex-private/<collection>/<topic>`.
