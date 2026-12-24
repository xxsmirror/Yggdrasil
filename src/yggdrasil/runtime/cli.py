"""Minimal CLI entrypoint (placeholder)."""

from __future__ import annotations

import typer

app = typer.Typer(
    help="Yggdrasil — local-first modular web data acquisition infrastructure.",
    no_args_is_help=True,
)


@app.command()
def health() -> None:
    """Placeholder health probe."""
    typer.echo("ygg is alive.")


if __name__ == "__main__":
    app()
