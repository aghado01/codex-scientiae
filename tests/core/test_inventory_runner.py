"""Concurrent inventory-tree batch planning, record verification, and end-to-end execution."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from core.inventory_runner import (
    InventoryPlanError,
    InventoryRecordError,
    InventoryRunConfig,
    InventoryRunError,
    artifact_reference,
    discover_articles,
    read_inventory_batch,
    run_inventory_batch,
    utc_now_iso,
    write_paper_run,
)
from core.inventory_runner.__main__ import main as cli_main
from jsonl_engine.engine import JsonlEngine

ROOT = Path(__file__).resolve().parents[2]


def _make_article(
    repo: Path,
    catalog_rel: str,
    slug: str,
    *,
    include_pdf: bool = True,
    files_count: int = 2,
) -> tuple[Path, dict]:
    article_dir = repo / catalog_rel / slug
    tex_dir = article_dir / f"{slug}-tex"
    tex_dir.mkdir(parents=True, exist_ok=True)
    (tex_dir / "main.tex").write_text(f"\\documentclass{{article}}\\begin{{document}}{slug}\\end{{document}}\n", encoding="utf-8")

    forms = [
        {
            "role": "latex-source-tree",
            "path": f"{slug}-tex",
            "format": "application/x-latex-source-tree",
            "entrypoint": "main.tex",
            "files": files_count,
            "tex_files": 1,
            "sha256": hashlib.sha256(f"tex:{slug}".encode()).hexdigest(),
        }
    ]
    if include_pdf:
        pdf_path = article_dir / f"{slug}.pdf"
        pdf_bytes = f"%PDF-1.4 fixture {slug}\n".encode()
        pdf_path.write_bytes(pdf_bytes)
        forms.append(
            {
                "role": "pdf-source",
                "path": f"{slug}.pdf",
                "format": "application/pdf",
                "bytes": len(pdf_bytes),
                "sha256": hashlib.sha256(pdf_bytes).hexdigest(),
            }
        )

    manifest = {
        "schema": "codex-scientiae/article/0.1",
        "state": "source-ready",
        "slug": slug,
        "source_forms": forms,
    }
    (article_dir / "article.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return article_dir, manifest


def _make_inventory(repo: Path, catalog_rel: str, slugs: list[str], *, folded: bool = False) -> Path:
    catalog_dir = repo / catalog_rel
    catalog_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for idx, slug in enumerate(slugs):
        sub = f"{catalog_rel}/topic-a" if folded else catalog_rel
        _, manifest = _make_article(repo, sub, slug, files_count=idx + 1)
        rel_prefix = f"topic-a/{slug}" if folded else slug
        relocated = json.loads(json.dumps(manifest))
        for form in relocated["source_forms"]:
            form["path"] = f"{rel_prefix}/{form['path']}"
        rows.append(relocated)

    inv_path = catalog_dir / "inventory.jsonl"
    header = {
        "__type__": "header",
        "kind": "inventory",
        "version": "0.1",
        "identity": ["/slug"],
        "count": len(rows),
        "key_comparison": "ordinal-ignore-case",
    }
    with JsonlEngine(output_path=str(inv_path)) as engine:
        engine.append(header)
        for row in rows:
            engine.append(row)
        engine.commit()
    return inv_path


def _write_worker(path: Path) -> Path:
    """Write a realistic Python inventory worker that honors assignment.json and write_paper_run."""
    path.write_text(
        dedent(
            """
            from __future__ import annotations

            import argparse
            import json
            import os
            import sys
            import time
            from pathlib import Path

            from core.inventory_runner import artifact_reference, utc_now_iso, write_paper_run

            def main() -> int:
                parser = argparse.ArgumentParser()
                parser.add_argument("--assignment", required=True)
                args = parser.parse_args()

                ctx = json.loads(Path(args.assignment).read_text(encoding="utf-8"))
                out_dir = Path(ctx["outDirectory"])
                slug = ctx["article"]["slug"]
                params = ctx.get("workerParameters", {})

                assert sys.dont_write_bytecode, "bytecode writes must be disabled"
                assert Path(os.environ["CDXSCI_TEMP"]).resolve() == Path(ctx["tempDirectory"]).resolve()
                assert Path(os.environ["CDXSCI_JSON_SCRATCH_ROOT"]).resolve() == Path(ctx["jsonScratchDirectory"]).resolve()

                started = utc_now_iso()
                base = {
                    "schema": "codex-scientiae/paper-run/1",
                    "jobId": ctx["jobId"],
                    "attemptId": ctx["attemptId"],
                    "experiment": ctx["experiment"],
                    "article": ctx["article"],
                    "producer": {
                        "engine": ctx["engine"],
                        "version": "0.1.0",
                        "commit": "test",
                        "worker": ctx["worker"],
                    },
                    "startedUtc": started,
                    "durationMs": 1.0,
                    "summary": {},
                    "artifacts": [],
                    "qualification": {"status": "not-requested", "issues": []},
                    "payload": {"schema": "fixture/paper-payload/1", "slug": slug},
                }

                if slug in params.get("sleep_slugs", []):
                    write_paper_run(out_dir, {**base, "status": "running", "endedUtc": None})
                    time.sleep(float(params.get("sleep_seconds", 5.0)))
                    return 0

                if slug in params.get("skip_record_slugs", []):
                    print(f"skipping record for {slug}")
                    return 0

                # Emit a running checkpoint first to verify running -> terminal replacement.
                write_paper_run(out_dir, {**base, "status": "running", "endedUtc": None})

                md_path = out_dir / "output.md"
                md_path.write_text(f"# {slug}\\n", encoding="utf-8")
                art = artifact_reference(out_dir, "output.md")

                if slug in params.get("fail_slugs", []):
                    write_paper_run(
                        out_dir,
                        {
                            **base,
                            "status": "failed",
                            "endedUtc": utc_now_iso(),
                            "summary": {"pages": 1, "errors": 1},
                            "artifacts": [art],
                            "qualification": {"status": "fail", "issues": ["planned failure"]},
                        },
                    )
                    print(f"planned failure for {slug}", file=sys.stderr)
                    return 1

                qual_status = params.get("qualification_status", "not-requested")
                write_paper_run(
                    out_dir,
                    {
                        **base,
                        "status": "complete",
                        "endedUtc": utc_now_iso(),
                        "summary": {"pages": 3, "bytes": len(md_path.read_bytes())},
                        "artifacts": [art],
                        "qualification": {"status": qual_status, "issues": []},
                    },
                )
                print(f"converted {slug}")
                return 0

            if __name__ == "__main__":
                raise SystemExit(main())
            """
        ).lstrip(),
        encoding="utf-8",
    )
    return path


def test_discover_articles_supports_folded_inventory_and_pdf_role(tmp_path: Path) -> None:
    (tmp_path / "artifacts").mkdir()
    _make_inventory(tmp_path, "supellex/gauntlet", ["2401.0001v1", "2401.0002v1"], folded=True)

    latex_articles = discover_articles(["supellex/gauntlet"], repository_root=tmp_path)
    assert [a.slug for a in latex_articles] == ["2401.0001v1", "2401.0002v1"]
    assert all(a.entrypoint == "main.tex" for a in latex_articles)

    pdf_articles = discover_articles(
        ["supellex/gauntlet/inventory.jsonl"],
        repository_root=tmp_path,
        source_role="pdf-source",
    )
    assert [a.slug for a in pdf_articles] == ["2401.0001v1", "2401.0002v1"]
    assert [a.entrypoint for a in pdf_articles] == ["2401.0001v1.pdf", "2401.0002v1.pdf"]

    with pytest.raises(InventoryPlanError, match="no source_form"):
        discover_articles(["supellex/gauntlet"], repository_root=tmp_path, source_role="html-source-tree")


def test_run_inventory_batch_concurrent_success_and_verified_readback(tmp_path: Path) -> None:
    (tmp_path / "artifacts").mkdir()
    _make_inventory(tmp_path, "supellex/gauntlet", ["paper-a", "paper-b", "paper-c"], folded=True)
    worker = _write_worker(tmp_path / "worker.py")
    progress_lines: list[str] = []

    outcome = run_inventory_batch(
        InventoryRunConfig(
            repository_root=tmp_path,
            engine="pdf2md",
            worker=worker,
            paths=["supellex/gauntlet"],
            source_role="pdf-source",
            worker_parameters={"qualification_status": "pass"},
            max_workers=2,
            require_qualification=True,
            fail_on_article_failure=True,
            progress=progress_lines.append,
        )
    )

    assert outcome.batch["status"] == "complete"
    assert outcome.batch["qualification"]["status"] == "pass"
    assert outcome.batch["coverage"] == {
        "expected": 3,
        "complete": 3,
        "failed": 0,
        "nonterminal": 0,
        "missing": 0,
        "invalid": 0,
        "unexpected": 0,
    }
    assert outcome.batch["totals"]["pages"] == 9.0
    assert outcome.executor["cleanup"]["State"] == "Confirmed"
    assert len(progress_lines) == 6  # 3 starts + 3 completions

    verified = read_inventory_batch(outcome.run_dir)
    assert len(verified.papers) == 3
    assert verified.record["totals"] == outcome.batch["totals"]

    # Mutating a published artifact must fail cryptographic verification.
    first_md = verified.papers[0].directory / "output.md"
    first_md.write_text("# tampered\n", encoding="utf-8")
    with pytest.raises(InventoryRecordError, match="changed artifact"):
        read_inventory_batch(outcome.run_dir)


def test_run_inventory_batch_accounts_for_failed_and_missing_workers(tmp_path: Path) -> None:
    (tmp_path / "artifacts").mkdir()
    _make_inventory(tmp_path, "supellex/staging", ["ok-1", "fail-1", "missing-1"])
    worker = _write_worker(tmp_path / "worker.py")

    outcome = run_inventory_batch(
        InventoryRunConfig(
            repository_root=tmp_path,
            engine="arxiv-html2md",
            worker=worker,
            paths=["supellex/staging"],
            worker_parameters={"fail_slugs": ["fail-1"], "skip_record_slugs": ["missing-1"]},
            max_workers=2,
            fail_on_article_failure=False,
        )
    )

    assert outcome.batch["status"] == "incomplete"
    assert outcome.batch["qualification"]["status"] == "incomplete"
    assert outcome.batch["coverage"] == {
        "expected": 3,
        "complete": 1,
        "failed": 1,
        "nonterminal": 0,
        "missing": 1,
        "invalid": 0,
        "unexpected": 0,
    }
    verified = read_inventory_batch(outcome.run_dir)
    assert len(verified.papers) == 2

    # Same run with fail_on_article_failure=True raises gate failure.
    with pytest.raises(InventoryRunError, match="gate failed"):
        run_inventory_batch(
            InventoryRunConfig(
                repository_root=tmp_path,
                engine="arxiv-html2md",
                worker=worker,
                paths=["supellex/staging"],
                worker_parameters={"fail_slugs": ["fail-1"]},
                max_workers=2,
                fail_on_article_failure=True,
            )
        )


def test_run_inventory_batch_enforces_execution_deadline(tmp_path: Path) -> None:
    (tmp_path / "artifacts").mkdir()
    _make_inventory(tmp_path, "supellex/staging", ["slow-1", "slow-2"])
    worker = _write_worker(tmp_path / "worker.py")
    run_dir = tmp_path / "artifacts" / "pdf2md" / "deadline-run"

    with pytest.raises(InventoryRunError, match="infrastructure errors"):
        run_inventory_batch(
            InventoryRunConfig(
                repository_root=tmp_path,
                engine="pdf2md",
                worker=worker,
                paths=["supellex/staging"],
                run_dir=run_dir,
                worker_parameters={"sleep_slugs": ["slow-1", "slow-2"], "sleep_seconds": 15.0},
                max_workers=1,
                process_timeout_seconds=30.0,
                execution_timeout_seconds=0.8,
                cleanup_timeout_seconds=15.0,
            )
        )

    batch = json.loads((run_dir / "batch.json").read_text(encoding="utf-8"))
    executor = json.loads((run_dir / "executor-execution.json").read_text(encoding="utf-8"))
    assert batch["status"] == "incomplete"
    assert executor["stopReason"] == "batch_deadline"
    assert executor["cleanup"]["State"] == "Confirmed"


def test_cli_entry_point_and_powershell_readback_interop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "artifacts").mkdir()
    _make_inventory(tmp_path, "supellex/staging", ["cli-1"])
    worker = _write_worker(tmp_path / "worker.py")
    run_dir = tmp_path / "artifacts" / "pdf2md" / "cli-run"

    exit_code = cli_main(
        [
            "--repository", str(tmp_path),
            "--engine", "pdf2md",
            "--worker", str(worker),
            "--path", "supellex/staging",
            "--run-dir", str(run_dir),
            "--max-workers", "1",
            "--fail-on-article-failure",
            "--json",
        ]
    )
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "complete"
    assert payload["coverage"]["complete"] == 1

    # Cross-language verification: inventory-records.psm1 Read-InventoryBatch reads the Python batch.
    pwsh = shutil.which("pwsh")
    psm1 = ROOT / "src" / "inventory-records" / "inventory-records.psm1"
    if pwsh and psm1.is_file():
        script = (
            f"Import-Module '{psm1}' -Force; "
            f"$b = Read-InventoryBatch '{run_dir}'; "
            "if ($b.Record.status -ne 'complete' -or $b.Papers.Count -ne 1) { exit 2 }"
        )
        proc = subprocess.run([pwsh, "-NoProfile", "-Command", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stdout + proc.stderr
