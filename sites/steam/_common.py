"""Shared helpers and HTTP headers for the Steam plugin."""

from __future__ import annotations

HEADERS = {
    "Accept": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}


def cents_to_cny(value: int | float | None) -> float:
    """Convert Steam price in cents (分) to yuan (元) float rounded to 2 decimals."""
    return round((value or 0) / 100.0, 2)


def store_url(app_id: int | str) -> str:
    """Build Steam store detail URL for an app id."""
    return f"https://store.steampowered.com/app/{app_id}/"
