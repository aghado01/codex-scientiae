# tests/

Repository tests are grouped by the source module or product shell they exercise. Durable fixtures
live beside the suite that owns them, for example `tests/jsonl_engine/fixtures/`.

| Framework | Physical container | Entrypoint | Notes |
|---|---|---|---|
| pytest | `test_*.py` | `python scripts/test.py` (`core.test_harness` + `core.batch_engine`) | Catalog-driven concurrent runner declared in `tests/catalog/suites.jsonl`. |
| Pester | `*.Tests.ps1` | `tests/run.ps1` | Standalone Pester 5/6 runner for remaining PowerShell modules (requires `CDXSCI_TEMP` under `artifacts/`). |

## Running Python tests

Use the repository Python test harness (`scripts/test.py`), which enforces `tests/conftest.py`'s
`artifacts/` temp boundary (`--basetemp`, `CDXSCI_TEMP`, `PYTHONDONTWRITEBYTECODE=1`,
`CDXSCI_PROCUREMENT_RATE_CLOCK`), runs file-split suites concurrently via `core.batch_engine`, and
compiles structured evidence under `artifacts/tests/_results/`:

```powershell
# Plan affected suites from git changes
.venv\Scripts\python.exe scripts/test.py --plan

# Run all suites concurrently
.venv\Scripts\python.exe scripts/test.py --all

# Run specific suites or a named batch
.venv\Scripts\python.exe scripts/test.py --suite procurement --suite jsonl-engine
.venv\Scripts\python.exe scripts/test.py --batch quick

# Inspect rollups from the newest run or audit the catalog
.venv\Scripts\python.exe scripts/test.py --rollup
.venv\Scripts\python.exe scripts/test.py --audit
```

## Running remaining Pester tests

`tests/run.ps1` runs Pester 5/6 on a file or directory. Set `CDXSCI_TEMP` to an absolute directory
under `artifacts/` first (or mint one via `New-TestSuiteRunDir` in `src/infrastructure/containment.ps1`):

```powershell
. .\src\infrastructure\containment.ps1
$runDir = New-TestSuiteRunDir -Suite infrastructure
$env:CDXSCI_TEMP = $runDir
pwsh -NoProfile -File tests/run.ps1 -Path tests/infrastructure
```

## Suite layout

| Directory | Owns |
|---|---|
| `tests/catalog/` | `suites.jsonl` test catalog for `scripts/test.py`. |
| `tests/core/` | `core.batch_engine`, `core.test_harness`, and `CodexScientiaeHost` tests. |
| `tests/jsonl_engine/` | Python `jsonl_engine` unit, concurrency, and golden tests. |
| `tests/jsonl_engine-client/` | PowerShell client wrapper and shell surface tests. |
| `tests/procurement/` | Procurement domain, provider, storage, and source extraction tests. |
| `tests/mcp-servers/` | `procurement_mcp` and `reader-mcp` tests. |
| `tests/pdf_extractor/` | PDF inline image extraction tests. |
| `tests/infrastructure/` | Repository path topology and PowerShell infrastructure tests. |
| `tests/inventory-records/` | `inventory-records.psm1` schema and record contract tests. |
