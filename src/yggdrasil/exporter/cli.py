"""``ygg-export`` — build-time commercial packager CLI.

Usage::

    ygg-export <site_id> --out <dir> [--sink csv|excel|markdown|jsonl]
                          [--worker watch|graph|media] [--overwrite] [--plan-only]

This is a **build-time** tool only (per ``10-architecture.md``): it is never
imported by ``contracts`` / ``capabilities`` / ``storage`` / ``runtime`` or
``sites``. It reads a site manifest, plans a minimal dependency graph, and
materialises a standalone, client-ready project.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from yggdrasil.exporter.builder import build_export
from yggdrasil.exporter.planner import plan_export

app = typer.Typer(
    help="Yggdrasil exporter — build a standalone commercial delivery package.",
    no_args_is_help=True,
)


@app.command()
def export(
    site_id: str = typer.Argument(..., help="Target site plugin id under sites/."),
    out: Path = typer.Option(  # noqa: B008
        ..., "--out", help="Output directory for the standalone package."
    ),
    sink: str | None = typer.Option(
        None, "--sink", help="csv | excel | markdown | jsonl (overrides manifest default)."
    ),
    worker: str | None = typer.Option(
        None, "--worker", help="watch | graph | media (overrides manifest entry worker)."
    ),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace an existing output directory."),
    plan_only: bool = typer.Option(
        False, "--plan-only", help="Only print the trimming plan; do not write anything."
    ),
    sites_dir: Path = typer.Option(  # noqa: B008
        Path("sites"), "--sites-dir", help="Site plugins directory (parent repo)."
    ),
) -> None:
    """Export a site plugin into a minimal, standalone client package."""
    try:
        plan = plan_export(sites_dir, site_id, sink=sink, worker=worker)
    except Exception as exc:  # noqa: BLE001 - surface a clean CLI error
        typer.echo(f"export planning failed: {exc}")
        raise typer.Exit(code=1)

    if plan_only:
        typer.echo(json.dumps(plan.__dict__, ensure_ascii=False, indent=2, default=list))
        return

    try:
        build_export(plan, out, overwrite=overwrite)
    except Exception as exc:  # noqa: BLE001 - surface a clean CLI error
        typer.echo(f"export build failed: {exc}")
        raise typer.Exit(code=1)

    typer.echo(f"exported site={plan.site_id} sink={plan.sink} worker={plan.worker} -> {out}")
    typer.echo(f"included {len(plan.files)} file(s); excluded {len(plan.excluded)}; "
               f"deps={plan.third_party_deps}")


if __name__ == "__main__":
    app()
