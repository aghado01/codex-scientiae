---
name: procurement-request
description: >
  Procure scholarly papers into a Codex Scientiae destination with the procurement MCP
  (cdxsci_procurement / scientiae-procurement) or batch CLI. Use when the user asks to procure,
  acquire, ingest, fetch, or drop arXiv/Zenodo papers, source tarballs, PDFs, or HTML papers into
  inventory or a workspace-relative folder under git-ignored supellex-private/, including a list of
  related papers to one nested destination. Use when the user runs /procurement-request.
---

Use the connected procurement MCP (`cdxsci_procurement` in Antigravity, `scientiae-procurement` in
other clients). Load its `procurement_request` prompt and follow that document. Do not read
`src/procurement`. There is no MCP tool named `procurement-request`; the lock-step tool is
`procure_source`.

For multi-paper batches or figure-heavy HTML papers that risk hitting the host MCP RPC timeout, run
the sequential CLI batch runner instead:
`.\.venv\Scripts\python.exe -B -m procurement.cli --catalog <dest> <id1> <id2> ...` (or `--from-file`).
It shares `rate-clock.json`, skips already-materialized leaves, halts cleanly on 429, and rebuilds
first-order `inventory.jsonl`.

The local corpus is git-ignored `supellex-private/`. Configured catalog `inventory` is
`supellex-private/staging`. A workspace-relative catalog is `supellex-private/<collection>/<topic>`.

After a batch, disposition each exception row: triage leaves it, manual repair finishes a
receipted leaf without a second download, and a rubber stamp closes an accepted witness gap.
