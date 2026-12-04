"""Typer + httpx CLI submitting batch JD fixtures over HTTP with X-API-Key."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer

cli = typer.Typer(help="Local Job Triage Batch CLI Importer (HTTP-only)")


@dataclass(slots=True)
class BatchSummary:
    """Counts returned by ingest_jsonl_file."""

    submitted: int = 0
    queued: int = 0
    exact_duplicates: int = 0
    possible_duplicates: int = 0
    errors: int = 0


def ingest_jsonl_file(
    fixtures_path: Path,
    *,
    base_url: str,
    api_key: str,
    client: httpx.Client | None = None,
) -> BatchSummary:
    """Read a JSONL file of job records and POST each to /api/jobs/capture."""
    summary = BatchSummary()
    headers = {"X-API-Key": api_key}
    own_client = client is None
    http = client or httpx.Client(base_url=base_url, timeout=10.0)
    try:
        with fixtures_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                raw_line = line.strip()
                if not raw_line:
                    continue
                payload: dict[str, Any] = json.loads(raw_line)
                payload.setdefault("source", "cli")
                payload.setdefault("extraction_method", "cli_batch")

                summary.submitted += 1
                resp = http.post("/api/jobs/capture", json=payload, headers=headers)
                if resp.status_code == 202:
                    data = resp.json()
                    summary.queued += 1
                    if data.get("is_possible_duplicate"):
                        summary.possible_duplicates += 1
                elif resp.status_code == 200:
                    summary.exact_duplicates += 1
                else:
                    summary.errors += 1
    finally:
        if own_client:
            http.close()

    return summary


@cli.command("ingest-batch")
def ingest_batch(
    fixtures: Annotated[
        Path, typer.Argument(exists=True, readable=True, help="Path to JSONL fixtures")
    ],
    base_url: Annotated[str, typer.Option(envvar="JOB_TRIAGE_URL")] = "http://127.0.0.1:8000",
    api_key: Annotated[str, typer.Option(envvar="APP_API_KEY")] = "",
) -> None:
    """Submit a JSONL batch of job descriptions to the local FastAPI service."""
    if not api_key:
        typer.echo("APP_API_KEY / --api-key is required", err=True)
        raise typer.Exit(code=2)
    summary = ingest_jsonl_file(fixtures, base_url=base_url, api_key=api_key)
    typer.echo(
        f"submitted={summary.submitted} queued={summary.queued} "
        f"exact_dup={summary.exact_duplicates} possible_dup={summary.possible_duplicates} "
        f"errors={summary.errors}"
    )
    if summary.errors > 0:
        raise typer.Exit(code=1)


@cli.command("eval-benchmark")
def eval_benchmark(
    fixtures: Annotated[Path, typer.Argument(exists=True, readable=True)],
    base_url: Annotated[str, typer.Option(envvar="JOB_TRIAGE_URL")] = "http://127.0.0.1:8000",
    api_key: Annotated[str, typer.Option(envvar="APP_API_KEY")] = "",
    timeout_seconds: Annotated[float, typer.Option()] = 120.0,
) -> None:
    """Submit fixtures and poll until queued jobs finish evaluating."""
    if not api_key:
        typer.echo("APP_API_KEY / --api-key is required", err=True)
        raise typer.Exit(code=2)
    summary = ingest_jsonl_file(fixtures, base_url=base_url, api_key=api_key)
    typer.echo(f"Ingested: queued={summary.queued}, exact_dup={summary.exact_duplicates}")

    deadline = time.monotonic() + timeout_seconds
    with httpx.Client(base_url=base_url, timeout=10.0) as http:
        while time.monotonic() < deadline:
            resp = http.get("/api/jobs", params={"limit": 200})
            resp.raise_for_status()
            items = resp.json()["items"]
            pending = [item for item in items if item["eval_status"] in ("CAPTURED", "EVALUATING")]
            if not pending:
                latencies = [
                    item["eval_latency_ms"]
                    for item in items
                    if item.get("eval_latency_ms") is not None
                ]
                avg_ms = sum(latencies) / len(latencies) if latencies else 0.0
                typer.echo(f"Benchmark complete: total={len(items)} avg_latency_ms={avg_ms:.1f}")
                return
            time.sleep(0.5)

    typer.echo("Benchmark timed out waiting for evaluations", err=True)
    raise typer.Exit(code=1)


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    cli()
